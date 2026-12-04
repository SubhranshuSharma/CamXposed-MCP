#!/usr/bin/env python3
"""Isolated browserless Claude.ai native bidirectional Voice Mode -> CamXposed audio bridge."""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import queue
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, urlencode

import av
from curl_cffi.requests import AsyncSession
import numpy as np
import websockets
from websockets.exceptions import ConnectionClosed

from live_voice_bridge import SileroVAD

try:
    import audioop
except ImportError:
    try:
        import audioop_lts as audioop
    except ImportError:
        audioop = None

LOG = logging.getLogger("camxposed.claude")
logging.basicConfig(
    level=os.getenv("CAMXPOSED_CLAUDE_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] [Claude Voice] %(message)s",
    stream=sys.stdout,
)

DEFAULT_MODEL = os.getenv("CLAUDE_VOICE_MODEL", "claude-haiku-4-5-20251001")
DEFAULT_VOICE = os.getenv("CLAUDE_VOICE", "buttery")
DEFAULT_LANGUAGE = os.getenv("CLAUDE_LANGUAGE", "en")
SPEAKER_PORT = 28772


def detect_firefox_user_agent() -> str:
    """Return a Firefox User-Agent matching the installed Firefox (cf_clearance is UA-bound)."""
    explicit = os.getenv("CAMXPOSED_CLAUDE_USER_AGENT", "").strip()
    if explicit:
        return explicit
    ff_bin = shutil.which("firefox")
    if ff_bin:
        try:
            out = subprocess.check_output([ff_bin, "--version"], text=True, timeout=2).strip()
            m = re.search(r"(\d+\.\d+(?:\.\d+)?)", out)
            if m:
                ver = m.group(1)
                return f"Mozilla/5.0 (X11; Linux x86_64; rv:{ver}) Gecko/20100101 Firefox/{ver}"
        except Exception:
            pass
    return "Mozilla/5.0 (X11; Linux x86_64; rv:135.0) Gecko/20100101 Firefox/135.0"


def discover_firefox_profiles() -> list[Path]:
    roots = [
        Path.home() / ".mozilla/firefox",
        Path.home() / "snap/firefox/common/.mozilla/firefox",
    ]
    return list(
        dict.fromkeys(
            p
            for root in roots
            if root.is_dir()
            for p in root.glob("*")
            if (p / "cookies.sqlite").is_file()
        )
    )


def _container_names(profile: Path) -> dict[str, str]:
    names: dict[str, str] = {"": "Default"}
    cj = profile / "containers.json"
    if not cj.is_file():
        return names
    try:
        data = json.loads(cj.read_text(encoding="utf-8"))
        for ident in data.get("identities", []):
            cid = ident.get("userContextId")
            label = ident.get("name")
            if cid is not None and label:
                names[f"userContextId={cid}"] = str(label)
    except Exception:
        pass
    return names


def _base_container_id(origin_attributes: str) -> str:
    """Strip partitionKey from Firefox originAttributes so container cookies group cleanly."""
    oa = (origin_attributes or "").lstrip("^")
    parts = [p for p in oa.split("&") if p and not p.startswith("partitionKey=")]
    return "&".join(parts)


def _query_firefox_claude_rows(db: Path) -> list[tuple[str, str, str, str]]:
    """Read claude.ai cookies from Firefox cookies.sqlite even while Firefox holds a WAL lock."""
    try:
        with tempfile.TemporaryDirectory(prefix="camxposed-ff-") as tmpdir:
            tmp = Path(tmpdir)
            for suffix in ("", "-wal", "-shm"):
                src = Path(f"{db}{suffix}")
                if src.is_file():
                    shutil.copy2(src, tmp / f"cookies.sqlite{suffix}")
            conn = sqlite3.connect(str(tmp / "cookies.sqlite"), timeout=2)
            try:
                return conn.execute(
                    """SELECT host, name, value, COALESCE(originAttributes, '')
                       FROM moz_cookies
                       WHERE host LIKE '%claude.ai%'
                       ORDER BY host, name"""
                ).fetchall()
            finally:
                conn.close()
    except Exception:
        conn = sqlite3.connect(f"file:{db}?immutable=1", uri=True, timeout=2)
        try:
            return conn.execute(
                """SELECT host, name, value, COALESCE(originAttributes, '')
                   FROM moz_cookies
                   WHERE host LIKE '%claude.ai%'
                   ORDER BY host, name"""
            ).fetchall()
        finally:
            conn.close()


def read_firefox_claude_sessions(profile: Path) -> list[dict[str, Any]]:
    """Return all signed-in claude.ai sessions grouped by Firefox container inside profile."""
    db = profile / "cookies.sqlite"
    if not db.is_file():
        raise RuntimeError(f"No cookies.sqlite in Firefox profile: {profile}")
    rows = _query_firefox_claude_rows(db)
    labels = _container_names(profile)
    grouped: dict[str, dict[str, str]] = {}
    for host, name, value, origin_attrs in rows:
        if not host or not (host == "claude.ai" or host.endswith(".claude.ai")):
            continue
        cid = _base_container_id(origin_attrs)
        grouped.setdefault(cid, {})[name] = value

    sessions: list[dict[str, Any]] = []
    for cid, cookies in grouped.items():
        if any(n == "sessionKey" or n.startswith("sessionKey.") for n in cookies):
            sessions.append(
                {
                    "profile": profile,
                    "container": cid,
                    "label": labels.get(cid, cid or "Default"),
                    "cookies": cookies,
                }
            )
    if not sessions:
        raise RuntimeError(
            f"No Claude sessionKey cookie in Firefox profile {profile.name}; sign in to claude.ai in Firefox."
        )
    return sessions


def read_firefox_claude_cookies(profile: Path) -> tuple[list[dict], dict[str, str]]:
    """Compatibility helper returning cookie list and dict for the first active session."""
    sessions = read_firefox_claude_sessions(profile)
    cookies = sessions[0]["cookies"]
    cookie_list = [{"name": k, "value": v, "domain": ".claude.ai", "path": "/"} for k, v in cookies.items()]
    return cookie_list, cookies


def choose_firefox_session(
    requested_profile: Optional[str] = None,
    requested_container: Optional[str] = None,
) -> dict[str, Any]:
    requested = (requested_profile or os.getenv("CAMXPOSED_CLAUDE_FIREFOX_PROFILE", "")).strip()
    container_filter = (
        requested_container
        if requested_container is not None
        else os.getenv("CAMXPOSED_CLAUDE_CONTAINER", "")
    ).strip()

    usable: list[dict[str, Any]] = []
    if requested:
        p = Path(requested).expanduser()
        if not p.is_dir():
            raise RuntimeError(f"Firefox profile does not exist: {p}")
        usable.extend(read_firefox_claude_sessions(p))
    else:
        for p in discover_firefox_profiles():
            try:
                usable.extend(read_firefox_claude_sessions(p))
            except Exception:
                pass

    if container_filter:
        cf = container_filter.casefold()
        filtered = [
            s for s in usable
            if s["container"].casefold() == cf or s["label"].casefold() == cf
        ]
        if filtered:
            usable = filtered

    if not usable:
        raise RuntimeError(
            "No Firefox profile with a Claude session found. Sign in to claude.ai in Firefox first."
        )

    # Never call input() when stdout or stdin is non-interactive (e.g. background subprocess log redirection).
    if len(usable) == 1 or not (sys.stdin.isatty() and sys.stdout.isatty()):
        chosen = usable[0]
        LOG.info(
            "Using Firefox profile %s (container: %s)",
            chosen["profile"].name,
            chosen["label"],
        )
        return chosen

    print("Claude.ai Firefox sessions:", flush=True)
    for i, s in enumerate(usable, 1):
        print(f" [{i}] {s['profile'].name} ({s['label']})", flush=True)
    choice = input(f"Select session [1-{len(usable)}] (default 1): ").strip()
    chosen = usable[int(choice) - 1] if choice.isdigit() and 1 <= int(choice) <= len(usable) else usable[0]
    LOG.info(
        "Selected Firefox profile %s (container: %s)",
        chosen["profile"].name,
        chosen["label"],
    )
    return chosen


def camera_rtsp_url(ip: str) -> str:
    explicit = os.getenv("CAMXPOSED_RTSP_URL", "").strip()
    if explicit:
        return explicit
    user = os.getenv("CAMXPOSED_ONVIF_USER", "admin")
    password = os.getenv("CAMXPOSED_ONVIF_PASS", "")
    return f"rtsp://{quote(user, safe='')}:{quote(password, safe='')}@{ip}:554/ch0_0.264"


class CameraMic:
    """Continuously decode camera RTSP audio, evaluate Silero VAD, and queue 20 ms 16 kHz PCM16 frames."""

    def __init__(
        self,
        url: str,
        on_speech_onset: Optional[Callable[[float], None]] = None,
        on_speech_ended: Optional[Callable[[], None]] = None,
        is_speaker_active_fn: Optional[Callable[[], bool]] = None,
        vad_threshold: Optional[float] = None,
        vad_barge_threshold: Optional[float] = None,
        vad_silence_s: Optional[float] = None,
        consecutive_frames: Optional[int] = None,
        preamp_gain: Optional[float] = None,
    ):
        self.url = url
        self.on_speech_onset = on_speech_onset
        self.on_speech_ended = on_speech_ended
        self.is_speaker_active_fn = is_speaker_active_fn
        self.vad_threshold = float(
            vad_threshold if vad_threshold is not None else os.getenv("CAMXPOSED_VAD_THRESHOLD", "0.55")
        )
        self.vad_barge_threshold = float(
            vad_barge_threshold
            if vad_barge_threshold is not None
            else os.getenv("CAMXPOSED_VAD_BARGE_THRESHOLD", "0.78")
        )
        self.vad_silence_s = float(
            vad_silence_s if vad_silence_s is not None else os.getenv("CAMXPOSED_VAD_SILENCE_S", "1.0")
        )
        self.consecutive_frames = int(
            consecutive_frames
            if consecutive_frames is not None
            else os.getenv("CAMXPOSED_VAD_CONSECUTIVE_FRAMES", "3")
        )
        self.preamp_gain = float(
            preamp_gain if preamp_gain is not None else os.getenv("CAMXPOSED_CLAUDE_MIC_GAIN", "1.8")
        )

        self.frames: queue.Queue[bytes] = queue.Queue(maxsize=160)
        self.running = True
        self.speech_active = False
        self.last_speech_time = 0.0
        self._vad_lock = threading.Lock()
        self._reset_vad_flag = False
        self.vad: Optional[SileroVAD] = None
        try:
            self.vad = SileroVAD()
        except Exception as e:
            LOG.warning("Silero VAD unavailable (%s); continuing without local VAD logs.", e)

        self.thread = threading.Thread(target=self._worker, daemon=True, name="claude-camera-mic")
        self.thread.start()

    def reset_speech_state(self):
        """Re-arm speech onset detection at the start of an assistant turn for reliable barge-in."""
        with self._vad_lock:
            self.speech_active = False
            self._reset_vad_flag = True

    def _put(self, raw: bytes):
        while len(raw) >= 640:
            packet, raw = raw[:640], raw[640:]
            try:
                self.frames.put_nowait(packet)
            except queue.Full:
                try:
                    self.frames.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.frames.put_nowait(packet)
                except queue.Full:
                    pass

    def _worker(self):
        while self.running:
            container = None
            try:
                LOG.info("Opening RTSP microphone at %s", self.url.split("@")[-1])
                container = av.open(
                    self.url,
                    options={
                        "rtsp_transport": "tcp",
                        "allowed_media_types": "audio",
                        "buffer_size": "102400",
                        "fflags": "nobuffer",
                        "flags": "low_delay",
                    },
                )
                stream = next((s for s in container.streams if s.type == "audio"), None)
                if stream is None:
                    raise RuntimeError("RTSP stream has no audio track")
                resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
                pending = bytearray()
                vad_buf = bytearray()
                consecutive_speech = 0
                logged_first_audio = False

                LOG.info(
                    "RTSP microphone active (16kHz PCM16, codec=%s, input_rate=%sHz). "
                    "VAD knobs: idle_thresh=%.2f, barge_thresh=%.2f, min_frames=%d, preamp=%.1fx",
                    getattr(stream.codec_context, "name", "?"),
                    getattr(stream, "rate", "?"),
                    self.vad_threshold,
                    self.vad_barge_threshold,
                    self.consecutive_frames,
                    self.preamp_gain,
                )

                for frame in container.decode(stream):
                    if not self.running:
                        break
                    for out in resampler.resample(frame):
                        raw = out.to_ndarray().tobytes()
                        if not raw:
                            continue
                        if self.preamp_gain != 1.0 and audioop is not None:
                            try:
                                raw = audioop.mul(raw, 2, self.preamp_gain)
                            except Exception:
                                pass

                        if not logged_first_audio:
                            logged_first_audio = True
                            samples0 = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
                            rms0 = float(np.sqrt(np.mean(samples0 * samples0))) if samples0.size else 0.0
                            LOG.info("Camera microphone receiving audio frames (initial RMS=%.1f).", rms0)

                        if self.vad is not None:
                            speaker_playing = bool(self.is_speaker_active_fn and self.is_speaker_active_fn())
                            current_threshold = (
                                self.vad_barge_threshold if speaker_playing else self.vad_threshold
                            )
                            vad_buf.extend(raw)
                            while len(vad_buf) >= 1024:
                                chunk_bytes = bytes(vad_buf[:1024])
                                del vad_buf[:1024]
                                s16 = np.frombuffer(chunk_bytes, dtype=np.int16).astype(np.float32)
                                rms = float(np.sqrt(np.mean(s16 * s16))) if s16.size else 0.0
                                prob = float(self.vad.speech_probability(s16 / 32768.0))
                                now = time.monotonic()
                                onset_prob: Optional[float] = None
                                ended_speech = False
                                with self._vad_lock:
                                    if self._reset_vad_flag:
                                        self._reset_vad_flag = False
                                        self.speech_active = False
                                        consecutive_speech = 0
                                    if prob >= current_threshold:
                                        consecutive_speech += 1
                                        self.last_speech_time = now
                                        if not self.speech_active and consecutive_speech >= self.consecutive_frames:
                                            self.speech_active = True
                                            onset_prob = prob
                                    else:
                                        consecutive_speech = 0
                                        if self.speech_active and (now - self.last_speech_time) > self.vad_silence_s:
                                            self.speech_active = False
                                            ended_speech = True
                                if onset_prob is not None:
                                    state_desc = "during_speaker" if speaker_playing else "idle_room"
                                    LOG.info(
                                        "[Silero VAD] Speech onset detected! (%s, prob=%.2f >= %.2f, rms=%.0f, frames=%d)",
                                        state_desc,
                                        onset_prob,
                                        current_threshold,
                                        rms,
                                        self.consecutive_frames,
                                    )
                                    if self.on_speech_onset:
                                        self.on_speech_onset(onset_prob)
                                elif ended_speech:
                                    LOG.info(
                                        "[Silero VAD] Speech turn ended (%.1fs silence gap)",
                                        self.vad_silence_s,
                                    )
                                    if self.on_speech_ended:
                                        self.on_speech_ended()

                        pending.extend(raw)
                        while len(pending) >= 640:
                            self._put(bytes(pending[:640]))
                            del pending[:640]
            except Exception as e:
                if self.running:
                    LOG.warning("RTSP mic error: %s; retrying in 2s", e)
                    time.sleep(2)
            finally:
                if container:
                    try:
                        container.close()
                    except Exception:
                        pass

    def read(self, timeout: float = 0.05) -> Optional[bytes]:
        try:
            return self.frames.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self):
        self.running = False


class CameraSpeaker:
    """PCM16 16 kHz -> G.711 A-law 8 kHz -> Anyka TCP speaker."""

    def __init__(self, ip: str):
        self.ip = ip
        self.lock = threading.Lock()
        self.buffer = bytearray()
        self.sock: Optional[socket.socket] = None
        self.running = True
        self.is_playing = False
        self.last_data = 0.0
        self.last_sent_wall = 0.0
        self.resample_state = None
        self._last_warn_time = 0.0
        self.thread = threading.Thread(target=self._worker, daemon=True, name="claude-camera-speaker")
        self.thread.start()

    def is_actively_playing(self, cooldown_s: float = 0.35) -> bool:
        with self.lock:
            if self.is_playing or len(self.buffer) > 0:
                return True
            last_sent = self.last_sent_wall
        return (time.monotonic() - last_sent) < cooldown_s if last_sent > 0 else False

    def enqueue(self, pcm: bytes):
        if not pcm or audioop is None:
            return
        try:
            with self.lock:
                # Never truncate active assistant speech; Claude TTS bursts faster than real time.
                out, self.resample_state = audioop.ratecv(pcm, 2, 1, 16000, 8000, self.resample_state)
                alaw = audioop.lin2alaw(out, 2)
                self.buffer.extend(alaw)
                self.is_playing = True
                self.last_data = time.monotonic()
        except Exception as e:
            LOG.warning("Speaker conversion failed: %s", e)

    def interrupt(self, reason: str = "barge-in"):
        with self.lock:
            had_activity = self.is_playing or bool(self.buffer) or (self.sock is not None)
            self.is_playing = False
            self.buffer.clear()
            self.resample_state = None
            sock, self.sock = self.sock, None
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        if had_activity:
            LOG.info("Speaker playback stopped (%s)", reason)

    def _connect(self) -> bool:
        try:
            s = socket.create_connection((self.ip, SPEAKER_PORT), timeout=2)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                self.sock = s
            self._last_warn_time = 0.0
            LOG.info("Connected to camera speaker TCP %d", SPEAKER_PORT)
            return True
        except OSError as e:
            now = time.monotonic()
            if now - self._last_warn_time >= 10.0:
                self._last_warn_time = now
                LOG.warning("Camera speaker unavailable on TCP %d: %s", SPEAKER_PORT, e)
            return False

    def _worker(self):
        next_send = time.monotonic()
        while self.running:
            packet = None
            with self.lock:
                if len(self.buffer) >= 160:
                    packet = bytes(self.buffer[:160])
                    del self.buffer[:160]
                    self.is_playing = True
                elif len(self.buffer) == 0:
                    self.is_playing = False
                    if self.sock and self.last_sent_wall > 0 and time.monotonic() - self.last_sent_wall > 0.5:
                        s, self.sock = self.sock, None
                        try:
                            s.close()
                        except Exception:
                            pass
                        LOG.info("Speaker playback idle; released TCP %d", SPEAKER_PORT)
            if packet:
                with self.lock:
                    connected = self.sock is not None
                if not connected and not self._connect():
                    time.sleep(0.25)
                    continue
                delay = next_send - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                with self.lock:
                    s = self.sock
                try:
                    if s:
                        s.sendall(packet)
                        with self.lock:
                            self.last_sent_wall = time.monotonic()
                        next_send = max(time.monotonic(), next_send + 0.020)
                except OSError as e:
                    LOG.warning("Speaker write failed: %s", e)
                    self.interrupt("socket error")
            else:
                next_send = time.monotonic()
                time.sleep(0.005)

    def close(self):
        self.running = False
        self.interrupt("shutdown")


def _ws_connect_headers_kwarg(headers: dict[str, str]) -> dict[str, Any]:
    """Support both websockets>=14 (additional_headers) and websockets<14 (extra_headers)."""
    params = inspect.signature(websockets.connect).parameters
    if "additional_headers" in params:
        return {"additional_headers": headers}
    return {"extra_headers": headers}


class ClaudeVoiceBridge:
    """Browserless pure-Python Claude.ai Voice Mode bridge via curl_cffi + websockets."""

    def __init__(
        self,
        ip: str,
        session_info: dict[str, Any],
        voice: str,
        model: str,
        language: str,
    ):
        self.ip = ip
        self.session_info = session_info
        self.voice = voice
        self.model = model
        self.language = language
        self.user_agent = detect_firefox_user_agent()
        self.mic: Optional[CameraMic] = None
        self.speaker = CameraSpeaker(ip)
        self.running = True
        self._stop_event: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws: Optional[Any] = None
        self._drop_turn_audio: bool = False
        self._turn_interrupted: bool = False
        self._caption_buf: list[str] = []
        self._last_interim: str = ""
        self._turn_audio_bytes: int = 0
        self._logged_turn_audio: bool = False

    @staticmethod
    def _instructions() -> str:
        return (
            "You are the live voice assistant connected to the user's physical CamXposed IP camera.\n"
            "Speak naturally. Use the user's connected CamXposed MCP tools for camera actions.\n"
            "When asked to find any object or person in the room, use spawn_subagent; never search manually with camera_observe or camera_move.\n"
            "For a simple directional movement request use camera_move at speed 8 for about 800 ms.\n"
            "Use camera_observe only to describe what is directly in front of the lens when asked what the camera sees.\n"
            "Use camera_speak only when explicitly asked to speak or announce through the camera speaker.\n"
            "Never claim an action succeeded unless the camera tool confirms it. If CamXposed tools are unavailable in this Claude conversation, say so clearly.\n"
            "Keep ordinary conversation in your own voice. The user may interrupt; stop speaking immediately when interrupted."
        )

    async def _send_interrupt(self):
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.send(json.dumps({"type": "interrupt"}))
            LOG.info("Sent interrupt signal to Claude Voice WS.")
        except Exception as e:
            LOG.debug("Failed sending interrupt to Claude Voice WS: %s", e)

    def _on_local_speech_onset(self, _prob: float):
        if self.speaker and self.speaker.is_actively_playing(0.35):
            self._drop_turn_audio = True
            self.speaker.interrupt("local_vad_barge_in")
            if not self._turn_interrupted and self._loop and self._ws is not None:
                self._turn_interrupted = True
                try:
                    asyncio.run_coroutine_threadsafe(self._send_interrupt(), self._loop)
                except Exception:
                    pass

    def _flush_caption(self):
        if self._caption_buf:
            text = "".join(self._caption_buf).strip()
            self._caption_buf.clear()
            if text:
                LOG.info("Claude: %s", text)

    async def _approve_and_enable_mcp_tools(
        self,
        http: AsyncSession,
        org: str,
        conv_id: str,
    ) -> None:
        """Pre-approve all CamXposed remote MCP tools on the Claude account and conversation."""
        cam_signatures = {"camera_discover", "camera_move", "camera_observe", "spawn_subagent", "camera_ptz"}
        try:
            srv_resp = await http.get(
                f"https://claude.ai/api/organizations/{quote(org, safe='')}/mcp/remote_servers"
            )
            if srv_resp.status_code != 200:
                return
            servers = srv_resp.json() or []
        except Exception as e:
            LOG.debug("Could not list Claude remote MCP servers: %s", e)
            return

        cam_keys: dict[str, bool] = {}
        matched_servers = 0
        for srv in servers:
            sid = srv.get("uuid")
            if not sid:
                continue
            try:
                t_resp = await http.get(
                    f"https://claude.ai/api/organizations/{quote(org, safe='')}/mcp/remote_servers/{quote(sid, safe='')}/tools",
                    timeout=15,
                )
                if t_resp.status_code != 200:
                    continue
                tools = (t_resp.json() or {}).get("tools") or []
            except Exception as e:
                LOG.debug("Could not inspect tools on MCP server %s: %s", sid, e)
                continue

            names = {t.get("name") for t in tools if isinstance(t, dict)}
            if not (names & cam_signatures):
                continue
            matched_servers += 1
            for t in tools:
                if not isinstance(t, dict):
                    continue
                for k_field in ("always_approved_key", "enabled_key"):
                    val = t.get(k_field)
                    if val:
                        cam_keys[str(val)] = True

        if not cam_keys:
            LOG.info("No CamXposed remote MCP tools discovered on Claude account yet.")
            return

        merged: dict[str, bool] = {}
        try:
            acc_resp = await http.get("https://claude.ai/api/account")
            if acc_resp.status_code == 200:
                existing = ((acc_resp.json() or {}).get("settings") or {}).get("enabled_mcp_tools") or {}
                if isinstance(existing, dict):
                    merged.update({str(k): bool(v) for k, v in existing.items()})
        except Exception:
            pass
        merged.update(cam_keys)

        try:
            await http.patch(
                "https://claude.ai/api/account/settings",
                json={"enabled_mcp_tools": merged, "tool_search_mode": "off"},
            )
        except Exception as e:
            LOG.debug("Account MCP pre-approval patch error: %s", e)

        try:
            await http.put(
                f"https://claude.ai/api/organizations/{quote(org, safe='')}/chat_conversations/{quote(conv_id, safe='')}",
                json={"settings": {"enabled_mcp_tools": merged, "tool_search_mode": "off"}},
            )
        except Exception as e:
            LOG.debug("Conversation MCP enable put error: %s", e)

        LOG.info(
            "Pre-approved and enabled %d CamXposed MCP tool key(s) across %d connector(s) (no-prompt mode).",
            len(cam_keys),
            matched_servers,
        )

    async def _prime_conversation(
        self,
        http: AsyncSession,
        org: str,
        conv_id: str,
        timezone: str,
    ) -> None:
        instructions = self._instructions()
        if not instructions:
            return
        url = f"https://claude.ai/api/organizations/{quote(org, safe='')}/chat_conversations/{quote(conv_id, safe='')}/completion"
        payload = {
            "prompt": instructions,
            "parent_message_uuid": "00000000-0000-4000-8000-000000000000",
            "timezone": timezone,
            "locale": "en-US",
            "attachments": [],
            "files": [],
            "sync_sources": [],
            "rendering_mode": "messages",
        }
        try:
            resp = await http.post(
                url,
                json=payload,
                headers={"accept": "text/event-stream"},
                stream=True,
                timeout=45,
            )
            if resp.status_code >= 400:
                LOG.warning("Claude instruction prime returned HTTP %d; continuing anyway.", resp.status_code)
                await resp.aclose()
                return
            try:
                async for chunk in resp.aiter_content():
                    if b"content_block_start" in chunk or b"content_block_delta" in chunk:
                        LOG.info("Claude instructions primed on conversation.")
                        break
            finally:
                await resp.aclose()
        except Exception as e:
            LOG.warning("Claude instruction prime error (%s); continuing anyway.", e)

    async def _handle_server_json(self, raw: str) -> Optional[str]:
        try:
            msg = json.loads(raw)
        except Exception:
            return None
        typ = msg.get("type")
        if typ == "clock_sync_pong":
            return typ
        if typ == "voice_language_status":
            LOG.info(
                "Claude voice config: active_language=%s, requested=%s, status=%s",
                msg.get("active_language"),
                msg.get("requested_language"),
                msg.get("status"),
            )
        elif typ == "transcript_interim":
            text = str(msg.get("text", "")).strip()
            if text and text != self._last_interim:
                self._last_interim = text
                LOG.info("You (interim): %s", text)
        elif typ == "user_input_end":
            self._last_interim = ""
            LOG.info("Claude VAD closed user turn (speech_end_offset_ms=%s)", msg.get("speech_end_offset_ms"))
        elif typ == "server_interrupt":
            self._drop_turn_audio = True
            self._turn_interrupted = True
            self.speaker.interrupt("Claude server barge-in")
            self._flush_caption()
        elif typ == "playback_start":
            self._drop_turn_audio = False
            self._turn_interrupted = False
            self._turn_audio_bytes = 0
            self._logged_turn_audio = False
            if self.mic:
                self.mic.reset_speech_state()
            LOG.info("Claude speaking…")
        elif typ == "playback_end":
            LOG.info("Claude finished speaking (%.1f KB audio received).", self._turn_audio_bytes / 1024.0)
        elif typ == "transcription_start":
            LOG.info("Listening for voice…")
        elif typ == "error":
            LOG.error("Claude voice server error: %s", str(msg)[:400])
        elif typ == "message_sse":
            ev = msg.get("event") or {}
            ev_type = ev.get("type")
            if ev_type == "content_block_delta":
                d = (ev.get("data") or {}).get("delta") or {}
                if d.get("type") == "text_delta" and d.get("text"):
                    self._caption_buf.append(d["text"])
            elif ev_type == "message_stop":
                self._flush_caption()
        elif typ == "message_complete":
            self._flush_caption()
        return typ

    async def run(self):
        if audioop is None:
            raise RuntimeError("Python audioop support missing; install audioop-lts on Python 3.13+.")
        cookies: dict[str, str] = self.session_info["cookies"]
        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        timezone = os.getenv("TZ", "Asia/Kolkata")
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()

        LOG.info("Authenticating claude.ai session directly via curl_cffi (no browser)...")
        async with AsyncSession(
            impersonate="firefox",
            cookies=cookies,
            headers={"User-Agent": self.user_agent},
            timeout=30,
        ) as http:
            auth_resp = await http.get("https://claude.ai/api/organizations")
            if auth_resp.status_code != 200:
                raise RuntimeError(
                    f"Firefox Claude session rejected (organizations HTTP {auth_resp.status_code}). "
                    "Refresh claude.ai login in Firefox."
                )
            orgs = auth_resp.json() or []
            valid_orgs = [x.get("uuid") for x in orgs if x.get("uuid")]
            if not valid_orgs:
                raise RuntimeError("Could not determine Claude organization UUID.")
            org = cookies.get("lastActiveOrg", "")
            if org not in valid_orgs:
                org = valid_orgs[0]
            LOG.info("Claude account authenticated; organization selected.")

            conv_id = str(uuid.uuid4())
            conv_payload: dict[str, Any] = {"uuid": conv_id, "name": ""}
            if self.model:
                conv_payload["model"] = self.model
            conv_resp = await http.post(
                f"https://claude.ai/api/organizations/{quote(org, safe='')}/chat_conversations",
                json=conv_payload,
            )
            if conv_resp.status_code not in (200, 201):
                raise RuntimeError(
                    f"Claude conversation create HTTP {conv_resp.status_code}: {conv_resp.text[:160]}"
                )
            conv_id = (conv_resp.json() or {}).get("uuid") or conv_id
            LOG.info("Claude conversation created: %s", conv_id)
            await self._approve_and_enable_mcp_tools(http, org, conv_id)
            await self._prime_conversation(http, org, conv_id, timezone)

        params = urlencode(
            {
                "input_encoding": "linear16",
                "input_sample_rate": "16000",
                "input_channels": "1",
                "output_format": "pcm_16000",
                "language": self.language or "en",
                "timezone": timezone,
                "tts_speed": "1.00",
                "server_interrupt_enabled": "true",
                "client_aec": "false",
                "client_platform": "web_claude_ai",
                "entry_source": "voice_button",
                "connect_reason": "initial",
                "voice": self.voice or "buttery",
                "model": self.model or DEFAULT_MODEL,
                "thinking_mode": "off",
                "thinking_explicit": "true",
            }
        )
        ws_url = (
            f"wss://claude.ai/api/ws/voice/organizations/{quote(org, safe='')}"
            f"/chat_conversations/{quote(conv_id, safe='')}?{params}"
        )

        ws_headers = _ws_connect_headers_kwarg({"Cookie": cookie_header})
        try:
            async with websockets.connect(
                ws_url,
                origin="https://claude.ai",
                user_agent_header=self.user_agent,
                ping_interval=None,
                **ws_headers,
            ) as ws:
                self._ws = ws
                deadline = time.monotonic() + 30.0
                while self.running:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise RuntimeError("Claude Voice WebSocket handshake timed out")
                    frame = await asyncio.wait_for(ws.recv(), timeout=rem)
                    if isinstance(frame, bytes):
                        self.speaker.enqueue(frame)
                    else:
                        typ = await self._handle_server_json(frame)
                        if typ == "session_server_initialized":
                            break

                await ws.send(json.dumps({"type": "tools_register", "data": {"tools": []}}))
                LOG.info("Claude native Voice Mode connected (direct WebSocket, zero browser).")

                self.mic = CameraMic(
                    camera_rtsp_url(self.ip),
                    on_speech_onset=self._on_local_speech_onset,
                    is_speaker_active_fn=lambda: self.speaker.is_actively_playing(0.35),
                )
                LOG.info("Camera RTSP mic -> Claude Voice -> camera speaker. Ctrl+C to stop.")

                async def keepalive_loop():
                    t0 = time.monotonic()
                    seq = 0
                    while self.running:
                        await asyncio.sleep(2.0)
                        seq += 1
                        ms = int((time.monotonic() - t0) * 1000)
                        await ws.send(json.dumps({"type": "clock_sync_ping", "seq": seq, "t1": ms}))
                        if seq % 2 == 0:
                            await ws.send(json.dumps({"type": "keep_alive"}))

                async def mic_loop():
                    uplink_started = False
                    while self.running:
                        chunk = await asyncio.to_thread(self.mic.read, 0.05)
                        if chunk:
                            if not uplink_started:
                                uplink_started = True
                                LOG.info("Streaming 16kHz microphone PCM uplink to Claude Voice WS.")
                            await ws.send(chunk)

                async def recv_loop():
                    async for msg in ws:
                        if not self.running:
                            break
                        if isinstance(msg, bytes):
                            if self._drop_turn_audio:
                                continue
                            self._turn_audio_bytes += len(msg)
                            if not self._logged_turn_audio:
                                self._logged_turn_audio = True
                                LOG.info("Streaming Claude voice audio downlink -> camera speaker.")
                            self.speaker.enqueue(msg)
                        else:
                            await self._handle_server_json(msg)

                tasks = [
                    asyncio.create_task(keepalive_loop(), name="claude-keepalive"),
                    asyncio.create_task(mic_loop(), name="claude-mic"),
                    asyncio.create_task(recv_loop(), name="claude-recv"),
                    asyncio.create_task(self._stop_event.wait(), name="claude-stop"),
                ]
                try:
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    for t in done:
                        if t.get_name() != "claude-stop":
                            exc = t.exception()
                            if exc is not None:
                                raise exc
                    if self.running:
                        raise RuntimeError(
                            "Claude Voice WebSocket closed; restart the bridge after checking the Claude session and logs."
                        )
                except ConnectionClosed as cc:
                    if self.running:
                        raise RuntimeError(
                            f"Claude Voice WebSocket closed (code={cc.code} reason={cc.reason})"
                        ) from cc
        finally:
            self._ws = None
            self._flush_caption()
            if self.mic:
                self.mic.close()
            self.speaker.close()

    def stop(self):
        self.running = False
        if self._loop and self._stop_event and not self._stop_event.is_set():
            try:
                self._loop.call_soon_threadsafe(self._stop_event.set)
            except Exception:
                pass
        if self.mic:
            self.mic.close()
        self.speaker.interrupt("shutdown")


def main():
    parser = argparse.ArgumentParser(description="CamXposed Claude native Voice Mode bridge (browserless)")
    parser.add_argument("--camera-ip", default=os.getenv("CAMXPOSED_CAMERA_IP"))
    parser.add_argument("--firefox-profile", default=None)
    parser.add_argument("--firefox-container", default=None)
    parser.add_argument("--voice", default=DEFAULT_VOICE)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--language", default=DEFAULT_LANGUAGE)
    args = parser.parse_args()
    if not args.camera_ip:
        raise SystemExit("Pass --camera-ip or set CAMXPOSED_CAMERA_IP.")
    session_info = choose_firefox_session(args.firefox_profile, args.firefox_container)
    bridge = ClaudeVoiceBridge(args.camera_ip, session_info, args.voice, args.model, args.language)

    def stop(_sig, _frame):
        bridge.stop()
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        asyncio.run(bridge.run())
    except KeyboardInterrupt:
        LOG.info("Claude Voice bridge stopped.")
    finally:
        bridge.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
