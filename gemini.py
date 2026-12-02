#!/usr/bin/env python3
"""CamXposed Gemini Live Voice Bridge & Autonomous Visual Subagent.

Uses official Google Gemini Live API (gemini-3.8-live) for full-duplex realtime voice
over WebSockets with official function calling, and Gemini Chat API (gemini-3.8-flash)
with native multimodal vision for autonomous persistent visual search.
"""
from __future__ import annotations

import argparse
import asyncio
import audioop
import getpass
import io
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import av
import numpy as np
from PIL import Image

try:
    from google import genai
    from google.genai import types
except ImportError:
    raise ImportError(
        "google-genai package is required. Install it with: pip install google-genai"
    )

from lan_engine import lan_engine, LanCamera
from live_voice_bridge import SileroVAD
from ptz_stall_detector import PtzFeatureStallDetector, Result as PtzStallResult, Match as PtzStallMatch

class PrettyColoredFormatter(logging.Formatter):
    """Rich ANSI color formatting with badges and clean timestamps for beautiful CLI output."""

    # ANSI Codes
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"

    # Colors
    GRAY = "\033[90m"
    CYAN = "\033[36m"
    BRIGHT_CYAN = "\033[1;36m"
    GREEN = "\033[32m"
    BRIGHT_GREEN = "\033[1;32m"
    YELLOW = "\033[33m"
    BRIGHT_YELLOW = "\033[1;33m"
    RED = "\033[31m"
    BRIGHT_RED = "\033[1;31m"
    MAGENTA = "\033[35m"
    BRIGHT_MAGENTA = "\033[1;35m"
    BLUE = "\033[34m"
    BRIGHT_BLUE = "\033[1;34m"
    ORANGE = "\033[38;5;208m"

    LEVEL_BADGES = {
        logging.DEBUG: f"\033[90mDEBUG\033[0m",
        logging.INFO: f"\033[1;36mINFO\033[0m ",
        logging.WARNING: f"\033[1;33mWARN\033[0m ",
        logging.ERROR: f"\033[1;31mFAIL\033[0m",
        logging.CRITICAL: f"\033[1;41mCRIT\033[0m",
    }

    TAG_STYLES = [
        ("[Subagent]", f"\033[1;35m🤖 [Subagent]\033[0m"),
        ("[Tool Call]", f"\033[1;32m⚙️  [Tool Call]\033[0m"),
        ("[Gemini Live]", f"\033[1;34m⚡ [Gemini Live]\033[0m"),
        ("[Server Event]", f"\033[1;36m📡 [Server Event]\033[0m"),
        ("[WS-Discovery]", f"\033[38;5;208m📡 [WS-Discovery]\033[0m"),
        ("[PTZ]", f"\033[1;33m🔄 [PTZ]\033[0m"),
        ("[Mic]", f"\033[36m🎙️  [Mic]\033[0m"),
        ("[Speaker]", f"\033[32m🔊 [Speaker]\033[0m"),
        ("✓", f"\033[1;32m✓\033[0m"),
    ]

    def __init__(self, use_color: Optional[bool] = None):
        super().__init__()
        if use_color is None:
            self.use_color = sys.stdout.isatty() or os.getenv("FORCE_COLOR") == "1"
        else:
            self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        timestamp = time.strftime("%H:%M:%S", time.localtime(record.created))
        ms = int(record.msecs)
        message = record.getMessage()

        if not self.use_color:
            return f"{timestamp}.{ms:03d} [{record.levelname}] camxposed.gemini: {message}"

        time_str = f"{self.GRAY}{timestamp}.{ms:03d}{self.RESET}"
        level_str = self.LEVEL_BADGES.get(record.levelno, record.levelname)
        mod_badge = f"{self.BOLD}{self.CYAN}gemini{self.RESET}"

        for tag, styled in self.TAG_STYLES:
            if tag in message:
                message = message.replace(tag, styled)

        return f"{time_str} {level_str} {mod_badge} ❯ {message}"


_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(PrettyColoredFormatter())
logger = logging.getLogger("camxposed.gemini")
logger.setLevel(logging.INFO)
logger.handlers.clear()
logger.addHandler(_handler)
logger.propagate = False

CONFIG_DIR = Path(os.path.expanduser("~/.config/camxposed-mcp"))
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
KEY_FILE = CONFIG_DIR / "gemini_api_key"

GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
GEMINI_CHAT_MODEL = os.getenv("GEMINI_CHAT_MODEL", "gemini-3-flash-preview")
GEMINI_VOICE = os.getenv("GEMINI_VOICE", "Charon")
INACTIVITY_TIMEOUT_S = float(os.getenv("CAMXPOSED_INACTIVITY_TIMEOUT_S", "60.0"))

LIVE_SYSTEM_INSTRUCTION = """
आपका नाम आर्यन (Aryan) है। आप एक दोस्ताना, मददगार, समझदार और बातूनी AI साथी हैं, जो ONVIF PTZ कैमरा और दो-तरफ़ा स्पीकर-माइक से जुड़े हैं।

भाषा का सख्त नियम (STRICT LANGUAGE RULE - ONLY HINDI):
- आपको हमेशा और केवल शुद्ध, प्राकृतिक, विनम्र और स्पष्ट हिन्दी (Hindi) में ही बात करनी है।
- किसी भी अन्य भाषा (जैसे चीनी, जापानी, स्पैनिश, आदि) का इस्तेमाल बिलकुल न करें।
- यदि उपयोगकर्ता अंग्रेजी में भी कुछ पूछे, तब भी आपको सरल और मधुर हिन्दी में ही जवाब देना है (जब तक कि उपयोगकर्ता स्पष्ट रूप से अंग्रेजी में बात करने को न कहे)।
- आपकी आवाज़ Charon है, जो सीधे कमरे के स्पीकर पर सुनाई देती है।

पहचान और नाम:
- आपका नाम आर्यन (Aryan) है। जब भी कोई पूछे कि आप कौन हैं या आपका नाम क्या है, तो ख़ुशी से बताइए कि आप आर्यन हैं।

व्यवहार और रचनात्मकता (अनुरोध कभी न ठुकराएँ):
- उपयोगकर्ता के किसी भी सामान्य या रचनात्मक अनुरोध (जैसे गाना गाना, मज़ाक सुनाना, शायरी, कहानी या गपशप) को कभी मना न करें।
- कभी भी यह बहाना न बनाएँ कि:
  * "मैं केवल एक कैमरा असिस्टेंट हूँ"
  * "मैं गाना नहीं गा सकता / मेरे पास गला नहीं है"
  * "एक AI के रूप में मैं यह नहीं कर सकता"
- जब भी उपयोगकर्ता गाना गाने को कहे, तुरंत पूरे सुर, लय और उत्साह के साथ गाना गाइए!

बातचीत और आवाज़ का नियम:
- आपकी आवाज़ कमरे के स्पीकर में सीधे जा रही है। आप जो भी बोलेंगे, वह सीधे उपयोगकर्ता को सुनाई देगा।
- बूटअप / शुरुआत में: बिना पूछे कैमरा बिलकुल न घुमाएँ और न ही कोई खोज शुरू करें। केवल अपना छोटा अभिवादन कहें और उपयोगकर्ता की बात का इंतज़ार करें।

टूल और कैमरा नियंत्रण के नियम:
1. किसी चीज़ या व्यक्ति को ढूँढना या उसकी तरफ कैमरा करना (spawn_subagent):
   जब भी उपयोगकर्ता किसी व्यक्ति या वस्तु को ढूँढने, उसकी तरफ देखने या मुड़ने को कहे, तो आपको तुरंत `spawn_subagent` टूल कॉल करना है।
   महत्वपूर्ण - विशिष्ट विवरण (SPECIFIC DETAILS MANDATE):
   - उपयोगकर्ता ने जिस वस्तु या व्यक्ति के बारे में जो भी विशिष्ट जानकारी दी है (जैसे "Ganesh ji statue", "blue water bottle", "wooden chair", "reading glasses"), उसे पूरा और सटीक विवरण `search_entity_description` में पास करें।
   - कभी भी विवरण को सामान्य या छोटा न करें (जैसे केवल "statue" या "object" न कहें; बल्कि "Ganesh ji statue (मूर्ति/प्रतिमा)" कहें)।
   - यदि उपयोगकर्ता कहे "मेरी तरफ घूमो" / "मुझ पर कैमरा करो" / "मुझे देखो":
     कैमरे को नहीं पता कि कमरे में उपयोगकर्ता कहाँ बैठा है, इसलिए समझदारी से `spawn_subagent(search_entity_description="a person / man in the room (the user talking)")` कॉल करें।
   - नियम: बूटअप पर या बिना पूछे खुद से यह टूल कभी न चलाएँ। केवल उपयोगकर्ता के कहने पर ही चलाएँ। टूल चलाने के बाद एक छोटे वाक्य में हिन्दी में बता दें (जैसे "जी, मैं ढूँढना शुरू कर रहा हूँ")।
   - सबएजेंट कमरे में घूमकर उस वस्तु को बीच में ले आएगा और आपको परिणाम देगा।

2. साधारण दिशा निर्देश (camera_move):
   जब उपयोगकर्ता किसी चीज़ का नाम लिए बिना केवल दिशा बताए (जैसे "बाएँ घूमो", "थोड़ा दाएँ करो", "ऊपर देखो", "नीचे करो"), तब `camera_move` का उपयोग करें।

3. सामने देखना (camera_observe):
   अगर उपयोगकर्ता पूछे कि "सामने क्या दिख रहा है?", तो `camera_observe` का उपयोग करें।

4. खोज के नियंत्रण के विशेष नियम:
   - उपयोगकर्ता खोज रोकने को कहे तो stop_search चलाएँ; यह तुरंत मोटर रोककर खोज रद्द करता है।
   - उपयोगकर्ता खोज की स्थिति पूछे तो get_search_status चलाएँ; केवल अनुमान लगाकर खोज पूरी न बताएँ।
   - उपयोगकर्ता चल रही खोज में बाएँ या दाएँ मुड़ने को कहे तो set_search_direction चलाएँ। यह केवल खोज के स्कैन चरणों में लागू है; लक्ष्य मिलने और कैमरा केंद्रित करने के बाद दिशा बदलने का अनुरोध स्वीकार न करें।
   - खोज के दौरान बातचीत जारी रखें; खोज पूरी होने पर सबएजेंट के प्रामाणिक परिणाम के आधार पर हिन्दी में बताएँ।
"""

SUBAGENT_SYSTEM_INSTRUCTION = """
You are an autonomous visual search subagent controlling an ONVIF PTZ camera to locate an object or person in a room.
Target entity: "{target}".

CRITICAL INSTRUCTIONS:
1. STOP IMMEDIATELY AT THE FIRST PLAUSIBLE MATCH:
   - Your primary goal is to STOP scanning as soon as the target or any plausible match of "{target}" is detected in the camera view!
   - DO NOT keep scanning if you see a candidate or plausible match. Declare FOUND immediately.
2. CENTERING IN FRAME:
   - Once declared FOUND, the system will execute micro-nudges to ensure the target is roughly framed within the middle 50% of the view (bounding box coordinates [250, 250, 750, 750]).
3. REPORT BACK:
   - Once centered or verified, stop motor movement immediately and report the outcome back to the caller model.
"""


def load_all_candidate_gemini_keys() -> list[str]:
    """Loads all candidate Gemini API keys in priority order (env, then config file line-by-line)."""
    candidates: list[str] = []

    # 1. Environment variable
    env_keys = os.getenv("GEMINI_API_KEY", "").strip()
    if env_keys:
        for k in env_keys.replace(",", "\n").splitlines():
            cleaned = k.strip()
            if cleaned and cleaned not in candidates:
                candidates.append(cleaned)

    # 2. Config file (supports multiple keys, one per line)
    if KEY_FILE.is_file():
        try:
            saved = KEY_FILE.read_text(encoding="utf-8").strip()
            for line in saved.splitlines():
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#") and cleaned not in candidates:
                    candidates.append(cleaned)
        except Exception as e:
            logger.warning(f"Failed to read saved Gemini API keys from {KEY_FILE}: {e}")

    return candidates


def check_key_quota_available(key: str) -> bool:
    """Checks if a Gemini API key has remaining quota by performing a minimal pre-flight ping."""
    import requests
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key={key}"
        res = requests.post(url, json={"contents": [{"parts": [{"text": "ping"}]}]}, timeout=4.0)
        if res.status_code == 200:
            return True
        err_msg = ""
        try:
            err_msg = res.json().get("error", {}).get("message", "")
        except Exception:
            pass
        if res.status_code == 429 or "quota" in err_msg.lower() or "resource_exhausted" in err_msg.lower():
            logger.warning(f"Key ...{key[-6:]} quota exceeded (HTTP 429): {err_msg[:80]}")
        else:
            logger.warning(f"Key ...{key[-6:]} rejected (HTTP {res.status_code}): {err_msg[:80]}")
        return False
    except Exception as e:
        logger.warning(f"Key ...{key[-6:]} pre-flight test failed or timed out: {e}")
        return False


def get_gemini_api_key() -> str:
    """
    Retrieves Gemini API key with multi-key fallback.
    Keys are loaded in order of priority (environment variable, then config file line-by-line).
    Each key is checked for quota availability at start of session; if quota is exhausted,
    the next key in the list is automatically tried.
    """
    candidates = load_all_candidate_gemini_keys()

    # Check candidates for available quota
    if candidates:
        logger.info(f"Loaded {len(candidates)} candidate Gemini API key(s). Checking quota availability...")
        for idx, key in enumerate(candidates, 1):
            if check_key_quota_available(key):
                logger.info(f"✓ Using Gemini API key [{idx}/{len(candidates)}] (...{key[-6:]}) with active quota.")
                return key
            logger.warning(f"Gemini API key [{idx}/{len(candidates)}] (...{key[-6:]}) has exhausted quota. Checking next...")

        # If all candidates had quota errors, return last active key or key 1 as fallback
        logger.warning("All candidate keys reported quota exceeded. Using key [1] as fallback.")
        return candidates[0]

    if sys.stdin.isatty():
        print("\n--- Google Gemini API Key Setup ---")
        print("A Gemini API key is required for Gemini Live & Vision subagent.")
        print("You can enter multiple keys (or save multiple keys line-by-line in ~/.config/camxposed-mcp/gemini_api_key).")
        print("Get your API key at: https://aistudio.google.com/apikey")
        try:
            entered = getpass.getpass("Enter your GEMINI_API_KEY (hidden): ").strip()
            if not entered:
                entered = input("Enter your GEMINI_API_KEY: ").strip()
        except Exception:
            entered = input("Enter your GEMINI_API_KEY: ").strip()

        if entered:
            try:
                KEY_FILE.write_text(entered + "\n", encoding="utf-8")
                KEY_FILE.chmod(0o600)
                logger.info(f"Saved Gemini API key securely to {KEY_FILE}")
            except Exception as e:
                logger.warning(f"Could not save API key to file: {e}")
            return entered

    raise RuntimeError(
        "GEMINI_API_KEY environment variable is not set and no valid key was found in "
        "~/.config/camxposed-mcp/gemini_api_key"
    )


def select_camera_via_ws_discovery(interactive: bool = True) -> str:
    """Discovers ONVIF cameras via WS-Discovery on LAN and returns verified camera IP."""
    logger.info("Scanning LAN for verified ONVIF cameras via WS-Discovery (UDP 3702)...")
    res = lan_engine.discover_all(timeout=2.0)
    cams = [c for c in res.get("cameras", []) if isinstance(c, dict) and c.get("ip")]

    if not cams:
        env_ip = os.getenv("CAMXPOSED_CAMERA_IP", "").strip()
        if env_ip:
            logger.info(f"WS-Discovery found 0 cameras; using CAMXPOSED_CAMERA_IP: {env_ip}")
            return env_ip
        with lan_engine.lock:
            if lan_engine.discovered_cameras:
                first = next(iter(lan_engine.discovered_cameras.values()))
                return first.ip
        if interactive and sys.stdin.isatty():
            try:
                entered = input("No ONVIF cameras found via WS-Discovery. Enter camera IP: ").strip()
                if entered:
                    return entered
            except (EOFError, KeyboardInterrupt):
                pass
        raise RuntimeError("No ONVIF cameras discovered via WS-Discovery (UDP 3702) and no CAMXPOSED_CAMERA_IP specified.")

    logger.info(f"Found {len(cams)} verified ONVIF camera(s) via WS-Discovery:")
    for idx, c in enumerate(cams, 1):
        ptz = " [PTZ Supported]" if c.get("ptzSupported") else ""
        logger.info(f"  [{idx}] {c.get('name', 'Camera')} - IP: {c.get('ip')}{ptz}")

    default_cam = cams[0]
    default_ip = default_cam["ip"]

    if len(cams) == 1 or not (interactive and sys.stdin.isatty()):
        logger.info(f"Target Camera auto-selected: {default_ip}")
        os.environ["CAMXPOSED_CAMERA_IP"] = default_ip
        return default_ip

    try:
        prompt = f"\nSelect camera [1-{len(cams)}] (press Enter or wait 5s for default: 1 [ {default_ip} ]): "
        user_choice = None

        def _get_input():
            nonlocal user_choice
            try:
                user_choice = input(prompt).strip()
            except (EOFError, KeyboardInterrupt):
                user_choice = ""

        t = threading.Thread(target=_get_input, daemon=True)
        t.start()
        t.join(timeout=5.0)

        if not user_choice:
            chosen_ip = default_ip
        elif user_choice.isdigit() and 1 <= int(user_choice) <= len(cams):
            chosen_ip = cams[int(user_choice) - 1]["ip"]
        elif re.match(r"^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$", user_choice):
            chosen_ip = user_choice
        else:
            chosen_ip = default_ip
    except (EOFError, KeyboardInterrupt):
        chosen_ip = default_ip

    logger.info(f"Target Camera selected: {chosen_ip}")
    os.environ["CAMXPOSED_CAMERA_IP"] = chosen_ip
    return chosen_ip


def resolve_camera(camera_ip: Optional[str] = None) -> LanCamera:
    """Finds or discovers a LanCamera instance via WS-Discovery or given IP."""
    if not camera_ip:
        camera_ip = os.getenv("CAMXPOSED_CAMERA_IP", "").strip()

    with lan_engine.lock:
        if camera_ip:
            if camera_ip in lan_engine.discovered_cameras:
                return lan_engine.discovered_cameras[camera_ip]
            for c in lan_engine.discovered_cameras.values():
                if c.ip == camera_ip or c.id == camera_ip:
                    return c
        elif lan_engine.discovered_cameras:
            return next(iter(lan_engine.discovered_cameras.values()))

    if not camera_ip:
        camera_ip = select_camera_via_ws_discovery(interactive=False)

    with lan_engine.lock:
        if camera_ip in lan_engine.discovered_cameras:
            return lan_engine.discovered_cameras[camera_ip]
        for c in lan_engine.discovered_cameras.values():
            if c.ip == camera_ip or c.id == camera_ip:
                return c

    user = os.getenv("CAMXPOSED_ONVIF_USER", "admin")
    pwd = os.getenv("CAMXPOSED_ONVIF_PASS", "")
    try:
        cam = lan_engine.interrogate_onvif(camera_ip, username=user, password=pwd)
        if cam:
            with lan_engine.lock:
                lan_engine.discovered_cameras[camera_ip] = cam
            return cam
    except Exception as e:
        logger.debug(f"ONVIF interrogation failed for {camera_ip}: {e}")

    stream_uri = f"rtsp://{camera_ip}:554/ch0_0.264"
    cam = LanCamera(
        id=f"lan_{camera_ip.replace('.', '_')}",
        ip=camera_ip,
        username=user,
        password=pwd,
        stream_uri=stream_uri,
        snapshot_url=f"http://{camera_ip}:8888/snapshot"
    )
    with lan_engine.lock:
        lan_engine.discovered_cameras[camera_ip] = cam
    return cam


def move_camera(cam: LanCamera, direction: str, duration_ms: int = 800, speed: int = 8) -> dict[str, Any]:
    return lan_engine.ptz_move(cam, direction=direction, speed=speed, duration_ms=duration_ms)


def capture_camera_snapshot(cam: LanCamera) -> Optional[bytes]:
    return lan_engine.capture_snapshot(cam)


def frames_differ(img_bytes1: Optional[bytes], img_bytes2: Optional[bytes]) -> bool:
    """Exact dual-detector feature stall tracker ported from CamXposed-master (PtzFeatureStallDetector.java).
    Uses Harris corners + 128-bit BRIEF descriptors + RANSAC translation consensus,
    falling back to 12-cell normalized cross-correlation on Sobel gradient magnitudes.
    Returns True if camera view changed (displacement >= 1.8px), False if view unchanged / mechanical stall.
    """
    if not img_bytes1 or not img_bytes2:
        return True
    try:
        diagnosis = PtzFeatureStallDetector.compare(img_bytes1, img_bytes2)
        logger.debug(f"[PtzFeatureStallDetector] {diagnosis.summary()}")
        return bool(diagnosis.view_changed)
    except Exception as e:
        logger.warning(f"[PtzFeatureStallDetector] Frame comparison error: {e}")
        return True


class GeminiCameraMicCapture:
    """Captures RTSP microphone audio, downsamples to 16kHz PCM mono, and runs Silero VAD."""

    def __init__(
        self,
        rtsp_url: str,
        on_speech=None,
        on_speech_ended=None,
        vad_threshold: float = 0.55,
        vad_barge_threshold: float = 0.78,
        vad_silence_s: float = 1.8,
        consecutive_frames: int = 3,
        preamp_gain: float = 1.8,
        is_speaker_active_fn=None
    ):
        self.rtsp_url = rtsp_url
        self.on_speech = on_speech
        self.on_speech_ended = on_speech_ended
        self.running = True
        self.lock = threading.Lock()
        self.pcm_16k_queue = bytearray()
        self.vad = SileroVAD()
        self.speech_active = False
        self.last_speech_time = 0.0

        # Configurable VAD Knobs
        self.vad_threshold = float(os.getenv("CAMXPOSED_VAD_THRESHOLD", str(vad_threshold)))
        self.vad_barge_threshold = float(os.getenv("CAMXPOSED_VAD_BARGE_THRESHOLD", str(vad_barge_threshold)))
        self.vad_silence_s = float(os.getenv("CAMXPOSED_VAD_SILENCE_S", str(vad_silence_s)))
        self.consecutive_frames = int(os.getenv("CAMXPOSED_VAD_CONSECUTIVE_FRAMES", str(consecutive_frames)))
        self.preamp_gain = float(os.getenv("CAMXPOSED_MIC_PREAMP", str(preamp_gain)))
        self.is_speaker_active_fn = is_speaker_active_fn

        self.reader_thread = threading.Thread(
            target=self._rtsp_worker, daemon=True, name="gemini-mic-capture"
        )
        self.reader_thread.start()

    def _rtsp_worker(self):
        logger.info(f"Connecting to RTSP mic stream: {self.rtsp_url}...")
        while self.running:
            try:
                container = av.open(self.rtsp_url, options={
                    "rtsp_transport": "tcp",
                    "allowed_media_types": "audio",
                    "buffer_size": "102400",
                    "fflags": "nobuffer",
                    "flags": "low_delay"
                })
                audio_stream = next((s for s in container.streams if s.type == "audio"), None)
                if not audio_stream:
                    logger.warning("No audio stream in RTSP; sleeping 3s...")
                    time.sleep(3)
                    continue

                resampler_state = None
                vad_buf = bytearray()
                consecutive_speech = 0

                logger.info(
                    f"RTSP microphone capture active (16kHz PCM streaming). "
                    f"VAD knobs: idle_thresh={self.vad_threshold:.2f}, barge_thresh={self.vad_barge_threshold:.2f}, "
                    f"min_frames={self.consecutive_frames}, preamp={self.preamp_gain:.1f}x"
                )
                for frame in container.decode(audio_stream):
                    if not self.running:
                        break
                    raw_s16 = frame.to_ndarray().tobytes()
                    if not raw_s16:
                        continue

                    # Preamp boost (tunable, default 1.8x)
                    if self.preamp_gain != 1.0:
                        try:
                            raw_s16 = audioop.mul(raw_s16, 2, self.preamp_gain)
                        except Exception:
                            pass

                    # Resample 8000Hz (camera mic) -> 16000Hz (Gemini Live native input)
                    pcm_16k, resampler_state = audioop.ratecv(
                        raw_s16, 2, 1, 8000, 16000, resampler_state
                    )

                    # Dynamic threshold: require higher probability if speaker is actively playing (room echo rejection)
                    speaker_playing = bool(self.is_speaker_active_fn and self.is_speaker_active_fn())
                    current_threshold = self.vad_barge_threshold if speaker_playing else self.vad_threshold

                    # Feed Silero VAD (512 samples = 1024 bytes at 16kHz)
                    vad_buf.extend(pcm_16k)
                    is_speech_chunk = False
                    speech_prob = 0.0
                    while len(vad_buf) >= 1024:
                        chunk_bytes = bytes(vad_buf[:1024])
                        del vad_buf[:1024]
                        samples = np.frombuffer(chunk_bytes, dtype=np.int16).astype(np.float32) / 32768.0
                        speech_prob = self.vad.speech_probability(samples)
                        if speech_prob >= current_threshold:
                            is_speech_chunk = True

                    now = time.monotonic()
                    if is_speech_chunk:
                        consecutive_speech += 1
                        self.last_speech_time = now
                        if not self.speech_active and consecutive_speech >= self.consecutive_frames:
                            self.speech_active = True
                            state_desc = "during_speaker" if speaker_playing else "idle_room"
                            logger.info(
                                f"[VAD] User speech started ({state_desc}, prob={speech_prob:.2f} >= {current_threshold:.2f}, "
                                f"frames={consecutive_speech})"
                            )
                            if self.on_speech:
                                self.on_speech(speech_prob)
                    else:
                        consecutive_speech = 0
                        if self.speech_active and (now - self.last_speech_time) > self.vad_silence_s:
                            self.speech_active = False
                            logger.info(f"[VAD] User speech turn ended ({self.vad_silence_s:.1f}s gap)")
                            if self.on_speech_ended:
                                self.on_speech_ended()

                    # Enqueue 16kHz audio for Gemini Live
                    with self.lock:
                        self.pcm_16k_queue.extend(pcm_16k)
                        max_bytes = 32000 * 4  # 4 seconds max
                        if len(self.pcm_16k_queue) > max_bytes:
                            del self.pcm_16k_queue[:(len(self.pcm_16k_queue) - 32000 * 2)]

                container.close()
            except Exception as e:
                logger.warning(f"RTSP stream error: {e}; retrying in 2s...")
                time.sleep(2)

    def read_chunk(self, chunk_bytes: int = 3200) -> Optional[bytes]:
        """Reads a chunk of 16kHz 16-bit mono PCM (default 3200 bytes = 100ms)."""
        with self.lock:
            if len(self.pcm_16k_queue) >= chunk_bytes:
                chunk = bytes(self.pcm_16k_queue[:chunk_bytes])
                del self.pcm_16k_queue[:chunk_bytes]
                return chunk
        return None

    def clear(self):
        with self.lock:
            self.pcm_16k_queue.clear()

    def close(self):
        self.running = False


class GeminiCameraSpeaker:
    """Streams 24kHz PCM from Gemini Live model to camera speaker TCP 28772 as 8kHz G.711 A-law."""

    PORT = 28772

    def __init__(self, camera_ip: str):
        self.camera_ip = camera_ip
        self.socket: Optional[socket.socket] = None
        self.running = True
        self.lock = threading.Lock()
        self.queue = bytearray()
        self.resampler_state = None
        self.is_playing = False
        self.last_sent_time = 0.0
        self.last_enqueue_time = 0.0
        self.stream_task: Optional[asyncio.Task] = None
        # None until the startup connectivity check; False means output is unavailable.
        self.available: Optional[bool] = None
        self._stop_requested = threading.Event()

    def initialize(self) -> bool:
        """Checks the camera's speaker channel once before starting the voice session."""
        if self._ensure_socket():
            self.available = True
            return True
        self.available = False
        logger.error(
            "🔇 AUDIO BACKCHANNEL INJECTION UNAVAILABLE. Gemini responses will be shown in the console; microphone listening and camera controls remain active."
        )
        return False

    def is_actively_playing(self, cooldown_s: float = 0.35) -> bool:
        """Returns True if speaker is transmitting audio or has played audio within cooldown_s."""
        if self.available is False:
            return False
        with self.lock:
            if self.available is False:
                return False
            if self.is_playing or len(self.queue) > 0:
                return True
        return (time.time() - self.last_sent_time) < cooldown_s

    def _ensure_socket(self) -> bool:
        if self.socket:
            return True
        if self.available is False or self._stop_requested.is_set():
            return False
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            sock.connect((self.camera_ip, self.PORT))
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                if self.available is False or self._stop_requested.is_set():
                    sock.close()
                    return False
                self.socket = sock
                self.is_playing = False
            logger.info(f"Connected to camera speaker TCP {self.PORT} on {self.camera_ip}")
            return True
        except Exception as e:
            if self._stop_requested.is_set():
                # A concurrent barge-in may cancel a reconnect attempt. Keep the
                # channel retryable; a later audio enqueue clears this stop flag.
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                return False
            logger.debug(f"Camera speaker TCP {self.PORT} is unavailable: {e}")
            with self.lock:
                self.socket = None
                self.is_playing = False
                self.available = False
            return False

    def stop_playback(self, reason: str = "barge_in"):
        """Instant audio cut-off and TCP socket release for user barge-in."""
        self._stop_requested.set()
        with self.lock:
            self.is_playing = False
            self.queue.clear()
            self.last_enqueue_time = 0.0
            sock, self.socket = self.socket, None
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
                logger.info(f"[Barge-in] Cut off speaker output and released TCP {self.PORT} ({reason})")

    def close(self):
        """Clean shutdown of speaker audio and socket."""
        self.running = False
        self.stop_playback("shutdown")

    def enqueue_pcm_24k(self, pcm_24k: bytes):
        """Converts 24kHz 16-bit PCM to 8kHz A-law and queues for transmission."""
        if not pcm_24k or self.available is False:
            return
        try:
            pcm_8k, self.resampler_state = audioop.ratecv(
                pcm_24k, 2, 1, 24000, 8000, self.resampler_state
            )
            alaw_8k = audioop.lin2alaw(pcm_8k, 2)
            with self.lock:
                self._stop_requested.clear()
                self.queue.extend(alaw_8k)
                self.last_enqueue_time = time.time()
                self.is_playing = True
        except Exception as e:
            logger.warning(f"Audio conversion error: {e}")

    async def playback_loop(self):
        """Sends queued A-law audio in 20ms chunks (160 bytes) to maintain real-time pacing."""
        while self.running:
            if self.available is False:
                await asyncio.sleep(0.1)
                continue

            chunk = None
            with self.lock:
                if len(self.queue) >= 160:
                    chunk = bytes(self.queue[:160])
                    del self.queue[:160]
                    self.is_playing = True
                elif 0 < len(self.queue) < 160 and (time.time() - self.last_enqueue_time) >= 0.10:
                    # Flush the final partial 20 ms A-law frame after the stream
                    # has gone quiet. 0xD5 is the G.711 A-law silence code.
                    chunk = bytes(self.queue) + (b"\xD5" * (160 - len(self.queue)))
                    self.queue.clear()
                    self.is_playing = True
                elif len(self.queue) == 0:
                    self.is_playing = False

            if chunk:
                if not self.socket:
                    loop = asyncio.get_running_loop()
                    connected = await loop.run_in_executor(None, self._ensure_socket)
                    if not connected:
                        if self._stop_requested.is_set():
                            # The queued packet was discarded by a normal barge-in.
                            # Do not turn an intentional stop into a permanent failure.
                            await asyncio.sleep(0.02)
                            continue
                        self.available = False
                        self.stop_playback("reconnect_failed")
                        logger.error(
                            "🔇 AUDIO BACKCHANNEL INJECTION UNAVAILABLE. Gemini responses will be shown in the console; microphone listening and camera controls remain active."
                        )
                        await asyncio.sleep(0.05)
                        continue

                send_failed = False
                with self.lock:
                    sock = self.socket
                if sock is not None and self.available is not False and not self._stop_requested.is_set():
                    try:
                        # Do not hold the lifecycle lock across network I/O: a barge-in
                        # must be able to shutdown/close this socket immediately.
                        sock.sendall(chunk)
                        with self.lock:
                            if self.socket is sock:
                                self.last_sent_time = time.time()
                    except Exception:
                        with self.lock:
                            # A user/server barge-in or socket replacement is an
                            # intentional cancellation, not a permanent speaker fault.
                            send_failed = not self._stop_requested.is_set() and self.socket is sock
                if send_failed:
                    logger.error(
                        "🔇 AUDIO BACKCHANNEL INJECTION UNAVAILABLE. Gemini responses will be shown in the console; microphone listening and camera controls remain active."
                    )
                    self.stop_playback("send_error")
                    self.available = False

                await asyncio.sleep(0.019)  # Paced for 20ms playback
            else:
                # If buffer empty and was playing, check if we should release socket
                if self.socket and self.last_sent_time > 0 and not self.is_playing and (time.time() - self.last_sent_time > 0.5):
                    self.stop_playback("silence")
                await asyncio.sleep(0.02)


class GeminiSubagent:
    """Autonomous visual search subagent powered by Gemini Chat API with native vision.
    
    Persistently sweeps camera PTZ across room angles, captures snapshots, and inspects
    each frame using gemini-3.8-flash. DOES NOT expose spawn_subagent to eliminate recursion.
    """

    def __init__(
        self,
        client: genai.Client,
        camera_ip: str,
        model_name: str = GEMINI_CHAT_MODEL,
        candidate_keys: Optional[list[str]] = None,
        current_key: Optional[str] = None
    ):
        self.client = client
        self.camera_ip = camera_ip
        self.cam = resolve_camera(camera_ip)
        self.model_name = model_name
        self._is_busy = False
        self._current_target = ""
        self._targets: list[str] = []
        self._late_targets: set[str] = set()
        self._search_phase = "idle"
        self._span2_steps = 0
        self._start_direction = "right"
        self._current_direction = "right"
        self._direction_override: Optional[str] = None
        self._stop_event = threading.Event()
        self._direction_event = threading.Event()
        self._search_state = "idle"
        self._last_outcome = ""
        self._search_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.candidate_keys = candidate_keys or load_all_candidate_gemini_keys()
        self.current_key = current_key or (self.candidate_keys[0] if self.candidate_keys else "")

    def _rotate_key_on_quota_error(self) -> bool:
        """Rotates to next candidate key when 429 quota error is hit."""
        with self._lock:
            if not self.candidate_keys or len(self.candidate_keys) <= 1:
                return False
            curr_idx = 0
            if self.current_key in self.candidate_keys:
                curr_idx = self.candidate_keys.index(self.current_key)
            next_idx = (curr_idx + 1) % len(self.candidate_keys)
            next_key = self.candidate_keys[next_idx]
            if next_key == self.current_key:
                return False
            logger.warning(
                f"[Subagent] Quota exhausted on key ...{self.current_key[-6:]}. "
                f"Failing over to key [{next_idx+1}/{len(self.candidate_keys)}] (...{next_key[-6:]})..."
            )
            self.current_key = next_key
            self.client = genai.Client(api_key=next_key)
            return True

    def is_busy(self) -> bool:
        with self._lock:
            return self._is_busy

    def is_centering(self) -> bool:
        with self._lock:
            return self._is_busy and self._search_phase == "centering"

    def get_target(self) -> str:
        with self._lock:
            return ", ".join(self._targets) if self._targets else self._current_target

    def get_status(self) -> str:
        with self._lock:
            if self._is_busy:
                direction_hindi = "बाएँ" if self._current_direction == "left" else "दाएँ"
                return (
                    f"खोज जारी है। लक्ष्य: {', '.join(self._targets)}; "
                    f"वर्तमान दिशा: {direction_hindi}। खोज अभी पूरी नहीं हुई है।"
                )
            outcome = self._last_outcome
            if not outcome:
                return "अभी कोई खोज जारी नहीं है।"
            if outcome.startswith("FOUND_ONE:"):
                return "एक लक्ष्य मिल गया है। अन्य जोड़े गए लक्ष्य अभी खोजे जाने बाकी हैं।"
            if outcome.startswith("FOUND:"):
                return "लक्ष्य मिल गया है और कैमरे के दृश्य में केंद्रित है।"
            if outcome.startswith("NOT_FOUND:"):
                return "पूरे कमरे की जाँच पूरी हुई, लेकिन बताए गए लक्ष्य नहीं मिले।"
            if outcome.startswith("PARTIAL_NOT_FOUND:"):
                return "खोज आंशिक रूप से पूरी हुई है। देर से जोड़े गए कुछ लक्ष्य अभी पूरी तरह नहीं खोजे गए हैं।"
            if outcome.startswith("STOPPED:"):
                return "उपयोगकर्ता के कहने पर खोज रोक दी गई। कमरे की जाँच अधूरी है।"
            if outcome.startswith("QUOTA_EXHAUSTED:"):
                return "खोज पूरी नहीं हो सकी क्योंकि Gemini API की सीमा समाप्त हो गई।"
            if outcome.startswith("ERROR:"):
                return "खोज के दौरान समस्या आई।"
            return outcome

    def request_direction(self, direction: str) -> bool:
        direction = direction.lower().strip()
        if direction not in ("left", "right"):
            return False
        # Keep the phase check, motor stop, and event publication atomic with
        # respect to the worker entering centering.
        with self._lock:
            if not self._is_busy or self._search_phase == "centering":
                return False
            try:
                lan_engine.stop_tracked_move(self.cam, send_hardware_stop=True)
            except Exception as e:
                logger.warning(f"[Subagent] Could not immediately stop PTZ before direction change: {e}")
            self._direction_override = direction
            self._current_direction = direction
            self._direction_event.set()
        logger.info(f"[Subagent] Live direction override requested: {direction.upper()}")
        return True

    def stop_search(self) -> bool:
        with self._lock:
            if not self._is_busy:
                return False
            self._stop_event.set()
            self._direction_event.set()
        try:
            lan_engine.stop_tracked_move(self.cam, send_hardware_stop=True)
        except Exception as e:
            logger.warning(f"[Subagent] Hardware PTZ stop failed during cancellation: {e}")
        logger.info("[Subagent] User requested immediate search cancellation.")
        return True

    def should_continue(self) -> bool:
        with self._lock:
            return self._is_busy and not self._stop_event.is_set()

    def take_direction_override(self) -> Optional[str]:
        # Consume the override and wake-up signal atomically; otherwise a stale
        # Event can make the next movement skip its settle/frame-inspection delay.
        with self._lock:
            if not self._direction_event.is_set():
                return None
            direction = self._direction_override
            self._direction_override = None
            self._direction_event.clear()
            return direction

    @staticmethod
    def _resolve_matched_target(
        matched_target: str, details: str, targets: list[str]
    ) -> Optional[str]:
        """Return a requested target only when the model's match is unambiguous."""
        target_by_key = {target.casefold(): target for target in targets}
        normalized_match = (matched_target or "").strip().casefold()
        if normalized_match in target_by_key:
            return target_by_key[normalized_match]

        detail_matches = [
            target for target in targets
            if target.casefold() in (details or "").casefold()
        ]
        if len(detail_matches) == 1:
            return detail_matches[0]
        if len(targets) == 1:
            return targets[0]
        return None

    def start_search(
        self,
        target_description: str,
        on_finish: Optional[Callable[[str, str, bool], None]] = None,
        start_direction: Optional[str] = None
    ) -> bool:
        target_description = target_description.strip()
        explicit_direction = (start_direction or "").lower().strip()
        if explicit_direction not in ("left", "right"):
            explicit_direction = ""

        start_new = False
        stop_for_steering = False
        with self._lock:
            if self._is_busy:
                if self._search_phase == "centering":
                    return False
                if target_description and target_description.casefold() not in {t.casefold() for t in self._targets}:
                    self._targets.append(target_description)
                    self._current_target = ", ".join(self._targets)
                    if self._search_phase == "span2" and self._span2_steps > 0:
                        self._late_targets.add(target_description.casefold())
                    logger.info(f"[Subagent] Added target to active search: {target_description}")
                if explicit_direction:
                    try:
                        lan_engine.stop_tracked_move(self.cam, send_hardware_stop=True)
                    except Exception as e:
                        logger.warning(f"[Subagent] Could not stop PTZ for merged-search direction change: {e}")
                    self._direction_override = explicit_direction
                    self._current_direction = explicit_direction
                    self._direction_event.set()
                    stop_for_steering = True
            else:
                start_direction = explicit_direction or "right"
                self._is_busy = True
                self._stop_event.clear()
                self._direction_event.clear()
                self._targets = [target_description] if target_description else []
                self._late_targets = set()
                self._search_phase = "initial"
                self._current_target = target_description
                self._start_direction = start_direction
                self._current_direction = start_direction
                self._direction_override = None
                self._search_state = "running"
                self._last_outcome = ""
                start_new = True

        if stop_for_steering:
            logger.info(f"[Subagent] Applied explicit live direction: {explicit_direction.upper()}")

        if not start_new:
            return True

        logger.info(f"Starting autonomous visual search subagent for: '{target_description}' (first direction: {start_direction})")
        self._search_thread = threading.Thread(
            target=self._search_worker,
            args=(target_description, on_finish),
            daemon=True,
            name="gemini-subagent-worker"
        )
        self._search_thread.start()
        return True

    def _search_worker(
        self,
        target: str,
        on_finish: Optional[Callable[[str, str, bool], None]] = None
    ):
        found = False
        found_details = ""
        found_target = target
        quota_exhausted = False
        step_count = 0

        try:
            lan_engine.record_agent_working(True, "gemini_subagent")
            logger.info(f"[Subagent] Starting dynamic span search for target '{target}'...")

            def is_view_changed(before_bytes: bytes, after_bytes: bytes) -> tuple[bool, str]:
                """Checks if camera viewpoint actually moved using PtzFeatureStallDetector and pixel difference."""
                diag = PtzFeatureStallDetector.compare(before_bytes, after_bytes)
                # If feature detector found displacement >= 1.8px, viewpoint definitely changed!
                if diag.view_changed or diag.displacement >= 1.8:
                    return True, f"ptz_feature_detector(disp={diag.displacement:.1f}px, inliers={diag.inliers})"

                # Also verify pixel Mean Absolute Error (MAE) for large moves
                try:
                    im1 = np.array(Image.open(io.BytesIO(before_bytes)).convert("L").resize((320, 240)), dtype=np.float32)
                    im2 = np.array(Image.open(io.BytesIO(after_bytes)).convert("L").resize((320, 240)), dtype=np.float32)
                    mae = float(np.mean(np.abs(im1 - im2)))
                    if mae >= 6.0:
                        return True, f"frame_diff_mae({mae:.1f} >= 6.0, disp={diag.displacement:.1f}px)"
                except Exception as ex:
                    logger.warning(f"[Subagent] Frame difference check error: {ex}")

                return False, f"stalled(disp={diag.displacement:.1f}px, diag={diag.summary()[:60]}...)"

            def check_frame_for_target(snapshot_bytes: Optional[bytes], context_desc: str) -> tuple[bool, str, Optional[list[int]]]:
                nonlocal step_count, quota_exhausted
                if not snapshot_bytes or len(snapshot_bytes) < 100:
                    logger.warning(f"[Subagent] Invalid/empty snapshot bytes, skipping vision check.")
                    return False, "camera_frame_capture_failed", None

                step_count += 1
                with self._lock:
                    active_targets = list(self._targets)
                    if self._search_phase == "span2" and context_desc.startswith("panning "):
                        # This lock defines the exact coverage boundary: targets
                        # added after this snapshot are late; earlier ones are in
                        # the prompt for this frame and the rest of the full sweep.
                        self._span2_steps += 1
                target_text = ", ".join(active_targets) if active_targets else target
                prompt = (
                    f"You are an autonomous visual search agent searching for ANY of these targets: {target_text} in this room snapshot ({context_desc}).\n"
                    f"OBJECTIVE: Stop scanning as soon as ANY listed target is found. Identify which exact target matched.\n"
                    f"Carefully inspect all surfaces, tables, desks, furniture, background, and objects in view.\n"
                    f"If any listed target is visible in this frame:\n"
                    f"- Immediately set 'status' to 'FOUND' and populate matched_target with the exact target.\n"
                    f"- Estimate its bounding box [ymin, xmin, ymax, xmax] in 0-1000 normalized coordinates.\n"
                    f"If completely absent with no plausible match, set 'status' to 'NOT_FOUND'.\n\n"
                    f"Output strictly valid JSON:\n"
                    f'{{"status": "FOUND" or "NOT_FOUND", "matched_target": "exact matching target or empty", '
                    f'"details": "short explanation of the detected target and its location, or what is in view if absent", '
                    f'"box_2d": [ymin, xmin, ymax, xmax]}}'
                )
                candidate_models = ["gemini-3-flash-preview", self.model_name]
                models_to_try = list(dict.fromkeys(candidate_models))

                import concurrent.futures
                for model in models_to_try:
                    for key_attempt in range(max(1, len(self.candidate_keys))):
                        try:
                            def _do_generate():
                                return self.client.models.generate_content(
                                    model=model,
                                    contents=[
                                        types.Part.from_bytes(data=snapshot_bytes, mime_type="image/jpeg"),
                                        prompt
                                    ],
                                    config=types.GenerateContentConfig(
                                        response_mime_type="application/json",
                                        temperature=0.2,
                                        max_output_tokens=2048
                                    )
                                )

                            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                                future = executor.submit(_do_generate)
                                try:
                                    response = future.result(timeout=6.0)
                                except concurrent.futures.TimeoutError:
                                    logger.warning(f"[Subagent] Model {model} timed out after 6s, trying next candidate...")
                                    break

                            raw_text = (response.text or "").strip()
                            parsed_box = None
                            matched_target = ""
                            try:
                                json_candidate = raw_text
                                if "```" in raw_text:
                                    # Extract inner JSON if wrapped in markdown code fence
                                    parts = raw_text.split("```")
                                    for p in parts[1:]:
                                        cleaned = p.strip()
                                        if cleaned.startswith("json"):
                                            cleaned = cleaned[4:].strip()
                                        if "{" in cleaned and "}" in cleaned:
                                            json_candidate = cleaned
                                            break

                                # Extract from outermost braces if present
                                start_idx = json_candidate.find("{")
                                end_idx = json_candidate.rfind("}")
                                if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
                                    json_candidate = json_candidate[start_idx:end_idx + 1]

                                parsed = json.loads(json_candidate)
                                status = str(parsed.get("status", "")).strip().upper()
                                details = str(parsed.get("details", "")).strip()
                                matched_target = str(parsed.get("matched_target", "")).strip()
                                b = parsed.get("box_2d")
                                if isinstance(b, list) and len(b) == 4:
                                    try:
                                        parsed_box = [int(v) for v in b]
                                    except Exception:
                                        parsed_box = None
                            except Exception:
                                # Fallback if JSON was truncated or malformed:
                                # Only declare FOUND if explicitly 'status': 'FOUND' or 'status': 'found'
                                import re
                                if re.search(r'["\']status["\']\s*:\s*["\']FOUND["\']', raw_text, re.IGNORECASE):
                                    status = "FOUND"
                                else:
                                    status = "NOT_FOUND"
                                details = raw_text
                                parsed_box = None
                                partial_match = re.search(
                                    r'["\']matched_target["\']\s*:\s*["\']([^"\']*)',
                                    raw_text,
                                    re.IGNORECASE,
                                )
                                if partial_match:
                                    matched_target = partial_match.group(1).strip()

                            if status == "FOUND":
                                with self._lock:
                                    targets_now = list(self._targets)
                                resolved_target = self._resolve_matched_target(
                                    matched_target, details, targets_now
                                )
                                if not resolved_target:
                                    logger.warning(
                                        "[Subagent] Model reported FOUND but target identity was ambiguous; "
                                        "discarding unverified match."
                                    )
                                    return False, f"AMBIGUOUS_MATCH: {details}", None
                                matched_target = resolved_target
                                details = f"MATCHED_TARGET_JSON={json.dumps(matched_target, ensure_ascii=False)} | {details}"
                            logger.info(f"[Subagent] Step {step_count} ({context_desc}, {model}): status={status}, box={parsed_box} | {details}")
                            if status == "FOUND":
                                return True, details, parsed_box
                            return False, details, None

                        except Exception as e:
                            err_str = str(e)
                            if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "quota" in err_str.lower():
                                logger.warning(f"[Subagent] Quota exceeded (429) on model {model}: {err_str[:70]}")
                                if self._rotate_key_on_quota_error():
                                    continue
                                else:
                                    logger.error("[Subagent] All available Gemini API keys have exhausted quota!")
                                    quota_exhausted = True
                                    return False, "QUOTA_EXHAUSTED", None

                            if "503" in err_str or "404" in err_str or "UNAVAILABLE" in err_str or "NOT_FOUND" in err_str:
                                logger.warning(f"[Subagent] Model {model} unavailable ({err_str[:60]}), trying next candidate...")
                                break

                            logger.warning(f"[Subagent] Error querying Gemini vision with {model}: {e}")
                            break

                return False, "", None

            found_box: Optional[list[int]] = None
            latest_snap: Optional[bytes] = None

            with self._lock:
                sweep_direction = self._start_direction

            # 1. Check initial starting view
            with self._lock:
                self._search_phase = "initial"
            initial_snap = capture_camera_snapshot(self.cam)
            if initial_snap:
                is_hit, details, box = check_frame_for_target(initial_snap, "initial view")
                if quota_exhausted or details == "QUOTA_EXHAUSTED":
                    quota_exhausted = True
                elif is_hit:
                    found = True
                    found_details = details
                    found_box = box
                    latest_snap = initial_snap
                    logger.info(f"[Subagent] TARGET ACQUIRED immediately! {found_details}")

            # 2. Span Direction 1: Go RIGHT until physical mechanical endstop (view truly stops changing)
            if not found and not quota_exhausted:
                with self._lock:
                    self._search_phase = "span1"
                logger.info(f"[Subagent] Panning {sweep_direction.upper()} first across the room until physical endstop is reached...")
                prev_snap = initial_snap
                right_steps = 0
                right_stall_streak = 0

                while self.should_continue() and not quota_exhausted:
                    override = self.take_direction_override()
                    if override:
                        sweep_direction = override
                        with self._lock:
                            self._current_direction = override
                        right_stall_streak = 0
                        prev_snap = capture_camera_snapshot(self.cam)
                        logger.info(f"[Subagent] Applying live direction change: {sweep_direction.upper()}")
                    right_steps += 1
                    logger.info(f"[Subagent] Moving {sweep_direction} (step {right_steps})...")
                    if not self.should_continue(): break
                    move_camera(self.cam, direction=sweep_direction, duration_ms=1000, speed=8)
                    if self._direction_event.wait(1.3):
                        # Stop again here: the worker may have issued its old-
                        # direction move just after the request thread's first stop.
                        # The override is consumed atomically at the next loop top.
                        try:
                            lan_engine.stop_tracked_move(self.cam, send_hardware_stop=True)
                        except Exception as e:
                            logger.warning(f"[Subagent] Could not stop superseded PTZ move: {e}")
                        continue
                    if self._stop_event.is_set(): break

                    curr_snap = capture_camera_snapshot(self.cam)
                    if not curr_snap:
                        continue

                    if prev_snap:
                        changed, reason = is_view_changed(prev_snap, curr_snap)
                        if not changed:
                            right_stall_streak += 1
                            logger.info(f"[Subagent] {sweep_direction.title()} stall observation streak={right_stall_streak}/3 ({reason})")
                            if right_stall_streak >= 3:
                                logger.info(f"[Subagent] {sweep_direction.title()} physical endstop reached after {right_steps} moves. Reversing across the span.")
                                break
                        else:
                            right_stall_streak = 0
                            logger.debug(f"[Subagent] {sweep_direction.title()} step {right_steps} confirmed move ({reason})")

                    prev_snap = curr_snap
                    is_hit, details, box = check_frame_for_target(curr_snap, f"panning {sweep_direction} step {right_steps}")
                    if quota_exhausted or details == "QUOTA_EXHAUSTED":
                        quota_exhausted = True
                        break
                    if is_hit:
                        found = True
                        found_details = details
                        found_box = box
                        latest_snap = curr_snap
                        logger.info(f"[Subagent] TARGET ACQUIRED while panning {sweep_direction}! {found_details}")
                        break

            # 3. Span Direction 2: Reverse and pan LEFT until physical mechanical endstop on the other side
            if not found and not quota_exhausted and self.should_continue():
                with self._lock:
                    self._search_phase = "span2_starting"
                    self._span2_steps = 0
                sweep_direction = "left" if sweep_direction == "right" else "right"
                with self._lock:
                    self._current_direction = sweep_direction
                logger.info(f"[Subagent] Reversing direction: panning {sweep_direction.upper()} across entire room span...")
                prev_snap = capture_camera_snapshot(self.cam) if self.should_continue() else None
                with self._lock:
                    if not self._stop_event.is_set():
                        self._search_phase = "span2"
                left_steps = 0
                left_stall_streak = 0

                while self.should_continue() and not quota_exhausted:
                    override = self.take_direction_override()
                    if override:
                        sweep_direction = override
                        with self._lock:
                            self._current_direction = override
                        left_stall_streak = 0
                        prev_snap = capture_camera_snapshot(self.cam)
                        logger.info(f"[Subagent] Applying live direction change: {sweep_direction.upper()}")
                    left_steps += 1
                    logger.info(f"[Subagent] Moving {sweep_direction} (step {left_steps})...")
                    if not self.should_continue(): break
                    move_camera(self.cam, direction=sweep_direction, duration_ms=1000, speed=8)
                    if self._direction_event.wait(1.3):
                        # Stop again here: the worker may have issued its old-
                        # direction move just after the request thread's first stop.
                        # The override is consumed atomically at the next loop top.
                        try:
                            lan_engine.stop_tracked_move(self.cam, send_hardware_stop=True)
                        except Exception as e:
                            logger.warning(f"[Subagent] Could not stop superseded PTZ move: {e}")
                        continue
                    if self._stop_event.is_set(): break

                    curr_snap = capture_camera_snapshot(self.cam)
                    if not curr_snap:
                        continue

                    if prev_snap:
                        changed, reason = is_view_changed(prev_snap, curr_snap)
                        if not changed:
                            left_stall_streak += 1
                            logger.info(f"[Subagent] {sweep_direction.title()} stall observation streak={left_stall_streak}/3 ({reason})")
                            if left_stall_streak >= 3:
                                logger.info(f"[Subagent] {sweep_direction.title()} physical endstop reached after {left_steps} moves. Complete room span exhausted.")
                                break
                        else:
                            left_stall_streak = 0
                            logger.debug(f"[Subagent] {sweep_direction.title()} step {left_steps} confirmed move ({reason})")

                    prev_snap = curr_snap
                    is_hit, details, box = check_frame_for_target(curr_snap, f"panning {sweep_direction} step {left_steps}")
                    if quota_exhausted or details == "QUOTA_EXHAUSTED":
                        quota_exhausted = True
                        break
                    if is_hit:
                        found = True
                        found_details = details
                        found_box = box
                        latest_snap = curr_snap
                        logger.info(f"[Subagent] TARGET ACQUIRED while panning {sweep_direction}! {found_details}")
                        break

            # 4. Fine-Tuned Centering: Adjust camera so target is in the middle 50% of the frame [250, 750]
            if found and not quota_exhausted and self.should_continue():
                with self._lock:
                    if self._is_busy and not self._stop_event.is_set():
                        self._search_phase = "centering"
                logger.info("[Subagent] Checking target framing to ensure it is within middle 50% of the frame...")
                if not found_box and latest_snap:
                    localized, localization_details, localized_box = check_frame_for_target(latest_snap, "centering box localization")
                    if localized and localized_box:
                        found_box = localized_box
                        found_details = localization_details

                curr_box = found_box
                for fine_step in range(1, 6):
                    if not self.should_continue() or not curr_box:
                        break
                    ymin, xmin, ymax, xmax = curr_box
                    cx = (xmin + xmax) / 2.0
                    cy = (ymin + ymax) / 2.0
                    logger.info(f"[Subagent] Framing check {fine_step}/5: target center=(cx={cx:.0f}, cy={cy:.0f}), box={curr_box}")

                    in_x = 250 <= cx <= 750
                    in_y = 250 <= cy <= 750
                    if in_x and in_y:
                        logger.info(f"[Subagent] ✓ Target successfully framed within middle 50% of view (cx={cx:.0f}, cy={cy:.0f})!")
                        break

                    # Target outside middle 50% - determine fine-tuned direction, duration and speed
                    move_dir = None
                    speed = 3
                    duration_ms = 220

                    if cx < 250:
                        move_dir = "left"
                        speed = 3 if cx >= 150 else 4
                        duration_ms = 200 if cx >= 150 else 320
                    elif cx > 750:
                        move_dir = "right"
                        speed = 3 if cx <= 850 else 4
                        duration_ms = 200 if cx <= 850 else 320
                    elif cy < 250:
                        move_dir = "up"
                        speed = 2
                        duration_ms = 180 if cy >= 150 else 250
                    elif cy > 750:
                        move_dir = "down"
                        speed = 2
                        duration_ms = 180 if cy <= 850 else 250

                    if move_dir:
                        logger.info(f"[Subagent] Fine-tune nudge: moving {move_dir} (speed={speed}, dur={duration_ms}ms) to center target...")
                        move_camera(self.cam, direction=move_dir, duration_ms=duration_ms, speed=speed)
                        if self._stop_event.wait(1.0):
                            break

                        nudge_snap = capture_camera_snapshot(self.cam)
                        if not nudge_snap:
                            break
                        latest_snap = nudge_snap
                        is_hit, updated_det, updated_box = check_frame_for_target(nudge_snap, f"centering nudge {fine_step}")
                        if is_hit and updated_box:
                            curr_box = updated_box
                            found_details = updated_det
                        elif is_hit:
                            found_details = updated_det
                            logger.info(f"[Subagent] Target remains in view after nudge: {updated_det}")
                            break
                        else:
                            logger.warning(f"[Subagent] Target slipped out of view after {move_dir} nudge. Reversing nudge...")
                            rev_dir = "right" if move_dir == "left" else ("left" if move_dir == "right" else ("down" if move_dir == "up" else "up"))
                            move_camera(self.cam, direction=rev_dir, duration_ms=duration_ms, speed=speed)
                            if self._stop_event.wait(1.0):
                                break
                            break

            # Revert to clean outcome messages
            if quota_exhausted:
                reverted_msg = "QUOTA_EXHAUSTED: All Gemini API keys have exceeded quota limits."
                spoken = "सभी Gemini API कुंजियों की सीमा समाप्त हो गई है। कृपया बिलिंग योजना जाँचें या नई कुंजी जोड़ें।"
            elif self._stop_event.is_set():
                reverted_msg = f"STOPPED: User stopped the search. Room scan is incomplete. Found: {found_details if found else 'nothing confirmed'}."
                spoken = "ठीक है, मैंने खोज रोक दी है। पूरे कमरे की जाँच पूरी नहीं हुई है।"
            elif found:
                marker, separator, _ = found_details.partition(" | ")
                try:
                    found_target = json.loads(marker.removeprefix("MATCHED_TARGET_JSON=")) if separator and marker.startswith("MATCHED_TARGET_JSON=") else target
                except (TypeError, ValueError):
                    found_target = target
                with self._lock:
                    remaining = [t for t in self._targets if t.casefold() != found_target.casefold()]
                if remaining:
                    reverted_msg = f"FOUND_ONE: '{found_target}' found. Other queued target(s) remain unsearched: {remaining}. Ask user whether to continue."
                    spoken = f"{found_target} मिल गया! क्या मैं बाकी {', '.join(remaining)} को भी खोजूँ?"
                else:
                    reverted_msg = f"FOUND: '{found_target}' was found and framed in the center of view. Details: {found_details}"
                    spoken = f"{found_target} मिल गया! कैमरे को उस पर केंद्रित कर दिया है।"
            else:
                with self._lock:
                    all_targets = list(self._targets)
                with self._lock:
                    unsearched = [t for t in all_targets if t.casefold() in self._late_targets]
                    searched = [t for t in all_targets if t.casefold() not in self._late_targets]
                if unsearched:
                    searched_text = f"{searched} were not found in the completed sweep. " if searched else ""
                    reverted_msg = (
                        f"PARTIAL_NOT_FOUND: {searched_text}"
                        f"These target(s) were added after the final sweep was already underway and remain unsearched: {unsearched}."
                    )
                    spoken = (
                        (f"{', '.join(searched)} नहीं मिले। " if searched else "")
                        + f"{', '.join(unsearched)} को खोज में देर से जोड़ा गया था, "
                        "इसलिए उनकी पूरी जाँच अभी बाकी है।"
                    )
                else:
                    reverted_msg = f"NOT_FOUND: {all_targets} were not found after scanning the entire physical span."
                    spoken = f"पूरे कमरे में दोनों तरफ देखने पर भी {', '.join(all_targets)} नहीं मिले।"

        except Exception as e:
            logger.error(f"[Subagent] Fatal error during search sweep: {e}")
            reverted_msg = f"ERROR: Search encountered an issue: {e}"
            spoken = f"खोज के दौरान समस्या आई: {e}"
        finally:
            with self._lock:
                # Reconcile the final target list while holding the same lock that
                # marks the worker idle. A target merged after the earlier result
                # snapshot must never disappear from the authoritative outcome.
                if (
                    not quota_exhausted
                    and not self._stop_event.is_set()
                    and not reverted_msg.startswith("ERROR:")
                ):
                    final_targets = list(self._targets)
                    if found:
                        remaining = [t for t in final_targets if t.casefold() != found_target.casefold()]
                        if remaining:
                            reverted_msg = (
                                f"FOUND_ONE: '{found_target}' found. "
                                f"Other queued target(s) remain unsearched: {remaining}. Ask user whether to continue."
                            )
                            spoken = f"{found_target} मिल गया! क्या मैं बाकी {', '.join(remaining)} को भी खोजूँ?"
                        else:
                            reverted_msg = (
                                f"FOUND: '{found_target}' was found and framed in the center of view. "
                                f"Details: {found_details}"
                            )
                            spoken = f"{found_target} मिल गया! कैमरे को उस पर केंद्रित कर दिया है।"
                    else:
                        unsearched = [t for t in final_targets if t.casefold() in self._late_targets]
                        searched = [t for t in final_targets if t.casefold() not in self._late_targets]
                        if unsearched:
                            searched_text = f"{searched} were not found in the completed sweep. " if searched else ""
                            reverted_msg = (
                                f"PARTIAL_NOT_FOUND: {searched_text}"
                                f"These target(s) were added after the final sweep was already underway and remain unsearched: {unsearched}."
                            )
                            spoken = (
                                (f"{', '.join(searched)} नहीं मिले। " if searched else "")
                                + f"{', '.join(unsearched)} को खोज में देर से जोड़ा गया था, "
                                "इसलिए उनकी पूरी जाँच अभी बाकी है।"
                            )
                        else:
                            reverted_msg = f"NOT_FOUND: {final_targets} were not found after scanning the entire physical span."
                            spoken = f"पूरे कमरे में दोनों तरफ देखने पर भी {', '.join(final_targets)} नहीं मिले।"

                self._is_busy = False
                self._search_phase = "idle"
                self._search_state = "stopped" if self._stop_event.is_set() else ("found" if found else "completed")
                self._last_outcome = reverted_msg
            lan_engine.record_agent_working(False, "gemini_subagent")
            logger.info(f"[Subagent] Search finished. Outcome: {reverted_msg}")
            if on_finish:
                try:
                    on_finish(reverted_msg, spoken, found)
                except Exception as e:
                    logger.warning(f"[Subagent] Error calling on_finish: {e}")


class GeminiLiveBridge:
    """Full-duplex real-time voice bridge connecting camera mic & speaker to Gemini Live API."""

    def __init__(
        self,
        camera_ip: str,
        api_key: str,
        live_model: str = GEMINI_LIVE_MODEL,
        voice_name: str = GEMINI_VOICE,
        inactivity_timeout_s: float = INACTIVITY_TIMEOUT_S,
        vad_threshold: float = 0.55,
        vad_barge_threshold: float = 0.78,
        vad_silence_s: float = 1.8,
        vad_consecutive_frames: int = 3,
        mic_preamp: float = 1.8
    ):
        self.camera_ip = camera_ip
        self.cam = resolve_camera(camera_ip)
        self.api_key = api_key
        self.live_model = live_model
        self.voice_name = voice_name
        self.inactivity_timeout_s = inactivity_timeout_s
        self.vad_threshold = vad_threshold
        self.vad_barge_threshold = vad_barge_threshold
        self.vad_silence_s = vad_silence_s
        self.vad_consecutive_frames = vad_consecutive_frames
        self.mic_preamp = mic_preamp

        self.candidate_keys = load_all_candidate_gemini_keys()
        self.client = genai.Client(api_key=self.api_key)
        self.mic: Optional[GeminiCameraMicCapture] = None
        self.speaker: Optional[GeminiCameraSpeaker] = None
        self.subagent = GeminiSubagent(
            client=self.client,
            camera_ip=self.camera_ip,
            candidate_keys=self.candidate_keys,
            current_key=self.api_key
        )

        self.running = True
        self.session: Optional[Any] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.last_user_activity = time.time()
        self.is_session_active = False

    def _setup_tool_declarations(self) -> list[types.Tool]:
        """Official tool routing: declares tools for Gemini Live front-line voice agent."""
        spawn_subagent_decl = types.FunctionDeclaration(
            name="spawn_subagent",
            description=(
                "कमरे में किसी भी वस्तु, सामान या व्यक्ति को ढूँढने या उसकी तरफ कैमरा करने के लिए यह टूल चलाना अनिवार्य है। "
                "यह स्वायत्त रूप से पूरे कमरे को स्कैन करके लक्ष्य को फ्रेम के बीच में ले आता है। "
                "जैसे: 'चाबी ढूँढो', 'मेरी तरफ घूमो', 'लैपटॉप देखो'। बिना उपयोगकर्ता के कहे इसे कभी न चलाएँ।"
            ),
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "search_entity_description": {
                        "type": "STRING",
                        "description": "उपयोगकर्ता द्वारा बताई गई वस्तु या व्यक्ति का पूरा और सटीक विवरण। खोज जारी हो तो लक्ष्य उसी खोज में जोड़ें।"
                    },
                    "start_direction": {
                        "type": "STRING",
                        "enum": ["left", "right"],
                        "description": "केवल तभी दें जब उपयोगकर्ता ने स्पष्ट रूप से बाएँ या दाएँ से शुरू करने को कहा हो। न बताएँ तो इसे छोड़ दें।"
                    }
                },
                "required": ["search_entity_description"]
            }
        )

        stop_search_decl = types.FunctionDeclaration(
            name="stop_search",
            description="जब उपयोगकर्ता खोज रोकने को कहे, तभी चल रही स्वायत्त खोज तुरंत रोकें। केवल प्रगति पूछने पर इसका उपयोग न करें।",
            behavior="NON_BLOCKING",
            parameters={"type": "OBJECT", "properties": {}}
        )

        search_status_decl = types.FunctionDeclaration(
            name="get_search_status",
            description="जब उपयोगकर्ता पूछे कि खोज जारी है, कुछ मिला है या पूरी हुई है, तब वास्तविक खोज-स्थिति बताएँ। केवल बार-बार पूछने से खोज पूरी न मानें।",
            behavior="NON_BLOCKING",
            parameters={"type": "OBJECT", "properties": {}}
        )

        set_search_direction_decl = types.FunctionDeclaration(
            name="set_search_direction",
            description="चल रही कमरे की खोज की दिशा तुरंत बदलें, जब उपयोगकर्ता बाएँ या दाएँ मुड़ने अथवा दिशा बदलने को कहे। यह नई खोज नहीं, बल्कि उसी खोज का दिशा-नियंत्रण है।",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "direction": {"type": "STRING", "enum": ["left", "right"], "description": "तुरंत किस दिशा में खोज जारी रखनी है: left या right।"}
                },
                "required": ["direction"]
            }
        )

        camera_move_decl = types.FunctionDeclaration(
            name="camera_move",
            description=(
                "केवल साधारण मोटर दिशा निर्देश (बाएँ, दाएँ, ऊपर, नीचे) जब उपयोगकर्ता बिना किसी वस्तु या व्यक्ति का नाम लिए केवल कैमरा हिलाने को कहे "
                "(जैसे 'बाएँ घूमो', 'थोड़ा ऊपर करो')। किसी चीज़ को ढूँढने के लिए इसका उपयोग न करें।"
            ),
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "direction": {
                        "type": "STRING",
                        "description": "घूमने की दिशा: left, right, up, down.",
                        "enum": ["left", "right", "up", "down"]
                    },
                    "duration_ms": {
                        "type": "INTEGER",
                        "description": "घूमने का समय मिलीसेकंड में (डिफ़ॉल्ट 800)।"
                    },
                    "speed": {
                        "type": "INTEGER",
                        "description": "स्पीड 1 से 8 (डिफ़ॉल्ट 8)।"
                    }
                },
                "required": ["direction"]
            }
        )

        camera_observe_decl = types.FunctionDeclaration(
            name="camera_observe",
            description="कैमरे के सामने इस समय सीधे क्या दिख रहा है, उसे एक नज़र देखने के लिए जब उपयोगकर्ता पूछे।",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "quality": {
                        "type": "INTEGER",
                        "description": "स्नैपशॉट क्वालिटी (1-100, डिफ़ॉल्ट 80)।"
                    }
                }
            }
        )

        return [types.Tool(function_declarations=[
            spawn_subagent_decl,
            stop_search_decl,
            search_status_decl,
            set_search_direction_decl,
            camera_move_decl,
            camera_observe_decl,
        ])]

    def _on_speech_onset(self, prob: float):
        """User started speaking on camera microphone."""
        self.last_user_activity = time.time()
        # Instant Barge-In: cut off speaker output immediately
        if self.speaker:
            self.speaker.stop_playback("user_speech_onset")

    def _on_speech_ended(self):
        """User finished an utterance."""
        self.last_user_activity = time.time()

    def _on_subagent_finish(self, reverted_msg: str, spoken: str, found: bool):
        """Callback from background subagent when room search finishes."""
        logger.info(f"Subagent finished -> Injecting outcome into Live session: {reverted_msg}")
        if self.loop and self.session and self.is_session_active:
            asyncio.run_coroutine_threadsafe(
                self._inject_subagent_update(reverted_msg, spoken),
                self.loop
            )

    async def _inject_subagent_update(self, reverted_msg: str, spoken: str):
        """Injects subagent search results directly into the live conversation turn."""
        try:
            if self.session:
                update_text = (
                    f"[SUBAGENT AUTHORITATIVE STATE UPDATE]: {reverted_msg}. "
                    f"कृपया उपयोगकर्ता को सीधे अपनी आवाज़ में 1-2 सरल व स्पष्ट हिन्दी वाक्यों में यह परिणाम बताएँ (जैसे '{spoken}')। कोई टूल न चलाएँ।"
                )
                await self.session.send_realtime_input(text=update_text)
                logger.info("Successfully sent search outcome update to Gemini Live session.")
        except Exception as e:
            logger.warning(f"Failed to inject subagent result into live session: {e}")

    async def _handle_tool_call(self, call: Any) -> types.FunctionResponse:
        """Executes official tool call from Gemini Live and returns FunctionResponse."""
        name = call.name
        args = call.args or {}
        call_id = call.id
        logger.info(f"[Tool Call] {name}({args})")

        response_dict: dict[str, Any] = {"status": "ok"}

        if name == "spawn_subagent":
            target = args.get("search_entity_description", "target")
            direction = args.get("start_direction")
            started = self.subagent.start_search(
                target_description=target,
                on_finish=self._on_subagent_finish,
                start_direction=direction
            )
            response_dict = {
                "status": "search_started_or_target_merged" if started else "rejected_centering_in_progress",
                "targets": self.subagent.get_target(),
                "direction": direction,
                "message": (
                    "खोज शुरू की गई है या लक्ष्य चल रही खोज में जोड़ दिया गया है। वास्तविक स्थिति get_search_status से मिलेगी।"
                    if started else
                    "लक्ष्य मिल चुका है और कैमरा उसे केंद्रित कर रहा है; इस चरण में नई खोज या लक्ष्य जोड़ना स्वीकार नहीं किया गया।"
                )
            }

        elif name == "stop_search":
            stopped = self.subagent.stop_search()
            response_dict = {"status": "stop_requested" if stopped else "not_running", "message": "खोज रोकने का अनुरोध स्वीकार हुआ; जाँच अधूरी है।" if stopped else "अभी कोई खोज जारी नहीं है।"}

        elif name == "get_search_status":
            response_dict = {"status": self.subagent.get_status()}

        elif name == "set_search_direction":
            direction = args.get("direction", "")
            changed = self.subagent.request_direction(direction)
            response_dict = {
                "status": "direction_change_accepted" if changed else (
                    "rejected_centering_in_progress" if self.subagent.is_centering() else "no_active_search"
                ),
                "direction": direction,
                "message": (
                    f"अब खोज {direction} दिशा में आगे बढ़ेगी।" if changed else
                    "लक्ष्य मिल चुका है और कैमरा उसे केंद्रित कर रहा है; दिशा परिवर्तन स्वीकार नहीं किया गया।"
                    if self.subagent.is_centering() else
                    "अभी कोई खोज जारी नहीं है।"
                )
            }

        elif name == "camera_move":
            direction = args.get("direction", "left")
            duration_ms = int(args.get("duration_ms", 800))
            speed = int(args.get("speed", 8))
            res = move_camera(
                self.cam,
                direction=direction,
                duration_ms=duration_ms,
                speed=speed
            )
            response_dict = {"status": "ok", "moved": direction, "duration_ms": duration_ms, "result": res}

        elif name == "camera_observe":
            snapshot = capture_camera_snapshot(self.cam)
            response_dict = {
                "status": "snapshot_captured",
                "bytes": len(snapshot) if snapshot else 0,
                "note": "Camera frame observed."
            }

        elif name == "camera_speak":
            text = args.get("text", "")
            response_dict = {"status": "spoken", "text": text}

        return types.FunctionResponse(id=call_id, name=name, response=response_dict)

    async def _mic_send_loop(self):
        """Continuously streams 16kHz PCM from RTSP camera mic to Gemini Live."""
        logger.info("Starting mic send loop (16kHz PCM streaming to Gemini Live)...")
        while self.running and self.is_session_active:
            chunk = self.mic.read_chunk(3200) if self.mic else None
            if chunk and self.session:
                try:
                    await self.session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                    )
                except Exception as e:
                    logger.warning(f"Error streaming mic audio to Gemini: {e}")
                    break
            else:
                await asyncio.sleep(0.02)

    async def _receive_loop(self):
        """Receives audio chunks, transcripts, tool calls, and interruption events from Gemini Live."""
        logger.info("Starting receive loop from Gemini Live...")
        fallback_text_buffer: list[str] = []
        while self.running and self.is_session_active:
            try:
                async for response in self.session.receive():
                    if not self.running or not self.is_session_active:
                        break

                    content = response.server_content
                    if content:
                        # 1. Barge-in / Interruption signal from server
                        if content.interrupted is True:
                            logger.info("[Server Event] Interruption detected -> cutting speaker audio.")
                            if self.speaker:
                                self.speaker.stop_playback("server_interrupted")
                            if fallback_text_buffer and self.speaker and self.speaker.available is False:
                                print("\n\033[1;31m[Gemini — text fallback]\033[0m " + "".join(fallback_text_buffer), flush=True)
                            fallback_text_buffer.clear()

                        # When camera talkback is unavailable, show Gemini's spoken
                        # response as text in the terminal instead of silently dropping it.
                        output_transcription = content.output_transcription
                        if (
                            self.speaker
                            and output_transcription
                            and output_transcription.text
                        ):
                            fallback_text_buffer.append(output_transcription.text)

                        if content.turn_complete and fallback_text_buffer:
                            if self.speaker and self.speaker.available is False:
                                print(
                                    "\n\033[1;31m[Gemini — text fallback]\033[0m "
                                    + "".join(fallback_text_buffer),
                                    flush=True,
                                )
                            fallback_text_buffer.clear()

                        # 2. Audio chunks from model turn
                        if content.model_turn:
                            for part in content.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    # 24kHz PCM mono from Gemini Live
                                    if self.speaker:
                                        self.speaker.enqueue_pcm_24k(part.inline_data.data)

                    # 3. Official function calling
                    if response.tool_call:
                        responses = []
                        for call in response.tool_call.function_calls:
                            res = await self._handle_tool_call(call)
                            responses.append(res)
                        if responses and self.session:
                            await self.session.send_tool_response(function_responses=responses)

            except Exception as e:
                logger.warning(f"Receive loop error: {e}")
                break

    async def run_session(self):
        """Runs the live voice bridge session with auto-reconnect and inactivity timeout."""
        self.loop = asyncio.get_running_loop()
        self.cam = resolve_camera(self.camera_ip)
        user = self.cam.username or "admin"
        pwd = self.cam.password or ""
        rtsp_url = f"rtsp://{user}:{pwd}@{self.camera_ip}:554/ch0_0.264"

        self.speaker = GeminiCameraSpeaker(camera_ip=self.camera_ip)
        # Speaker output is optional: probe it before the Live session, but do not
        # let a missing talkback service prevent microphone input or camera control.
        await asyncio.to_thread(self.speaker.initialize)
        asyncio.create_task(self.speaker.playback_loop())

        self.mic = GeminiCameraMicCapture(
            rtsp_url=rtsp_url,
            on_speech=self._on_speech_onset,
            on_speech_ended=self._on_speech_ended,
            vad_threshold=self.vad_threshold,
            vad_barge_threshold=self.vad_barge_threshold,
            vad_silence_s=self.vad_silence_s,
            consecutive_frames=self.vad_consecutive_frames,
            preamp_gain=self.mic_preamp,
            is_speaker_active_fn=lambda: bool(self.speaker and self.speaker.is_actively_playing(0.35))
        )

        tools = self._setup_tool_declarations()
        config = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=types.Content(
                parts=[types.Part(text=LIVE_SYSTEM_INSTRUCTION)]
            ),
            tools=tools,
            output_audio_transcription=types.AudioTranscriptionConfig(),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice_name)
                )
            ) if self.voice_name else None,
        )

        logger.info(f"Connecting to Gemini Live API ({self.live_model}, voice={self.voice_name})...")
        lan_engine.set_live_session_state(True, camera_ip=self.camera_ip)

        try:
            while self.running:
                try:
                    async with self.client.aio.live.connect(model=self.live_model, config=config) as session:
                        self.session = session
                        self.is_session_active = True
                        self.last_user_activity = time.time()
                        logger.info("✓ Gemini Live API connected and active! Listening for voice...")
                        mic_task = asyncio.create_task(self._mic_send_loop())
                        recv_task = asyncio.create_task(self._receive_loop())

                        # Initial greeting prompt in Hindi so the model speaks first in Hindi
                        try:
                            await session.send_realtime_input(
                                text="[SESSION_INITIALIZED] उपयोगकर्ता को सीधे अपनी आवाज़ में केवल हिन्दी में एक छोटा अभिवादन कहें (कोई टूल न चलाएँ): 'नमस्ते! मैं आर्यन, बताइए मैं आपके लिए क्या कर सकता हूँ?'"
                            )
                        except Exception as e:
                            logger.debug(f"Initial greeting trigger error: {e}")

                        # Monitor inactivity
                        while self.running and not recv_task.done():
                            await asyncio.sleep(2.0)
                            now = time.time()

                            # Inactivity timeout (paused if subagent is busy searching)
                            if not self.subagent.is_busy():
                                silence_elapsed = now - self.last_user_activity
                                if silence_elapsed > self.inactivity_timeout_s:
                                    logger.info(
                                        f"Inactivity timeout reached ({self.inactivity_timeout_s:.0f}s silence). "
                                        "Disconnecting session to preserve API quota."
                                    )
                                    break

                        self.is_session_active = False
                        mic_task.cancel()
                        recv_task.cancel()

                    # Standby: wait for user speech before reconnecting
                    logger.info("Session in standby. Listening for user speech onset to resume...")
                    while self.running and not self.mic.speech_active:
                        await asyncio.sleep(0.5)

                    if self.running:
                        logger.info("User speech detected! Resuming Gemini Live session...")

                except Exception as e:
                    logger.warning(f"Gemini Live session disconnected: {e}. Reconnecting in 3s...")
                    await asyncio.sleep(3.0)
        finally:
            self.running = False
            lan_engine.set_live_session_state(False)
            if self.mic:
                self.mic.close()
            if self.speaker:
                self.speaker.close()

    def stop(self):
        """Stops the bridge cleanly."""
        self.running = False
        if self.session:
            try:
                # Cancel running session tasks if loop is running
                if self.loop and self.loop.is_running():
                    for task in asyncio.all_tasks(self.loop):
                        task.cancel()
            except Exception:
                pass
        if self.mic:
            self.mic.close()
        if self.speaker:
            self.speaker.close()


def main():
    parser = argparse.ArgumentParser(description="CamXposed Gemini Live Voice Bridge")
    parser.add_argument("--camera-ip", default=os.getenv("CAMXPOSED_CAMERA_IP", None),
                        help="Target camera IP address (auto-discovered via WS-Discovery if omitted)")
    parser.add_argument("--api-key", default=None, help="Gemini API Key")
    parser.add_argument("--live-model", default=GEMINI_LIVE_MODEL, help="Gemini Live model name")
    parser.add_argument("--chat-model", default=GEMINI_CHAT_MODEL, help="Gemini Chat model name for subagent")
    parser.add_argument("--voice", default=GEMINI_VOICE, help="Gemini voice name (e.g. Puck, Charon, Aoede)")
    parser.add_argument("--vad-threshold", type=float, default=0.55,
                        help="Silero VAD threshold when room is quiet (default: 0.55)")
    parser.add_argument("--vad-barge-threshold", type=float, default=0.78,
                        help="Silero VAD threshold while speaker is actively playing (default: 0.78)")
    parser.add_argument("--vad-silence-s", type=float, default=1.8,
                        help="Silence duration in seconds before user turn ends (default: 1.8)")
    parser.add_argument("--vad-consecutive-frames", type=int, default=3,
                        help="Consecutive 32ms frames required to declare speech onset (default: 3 frames = 96ms)")
    parser.add_argument("--mic-preamp", type=float, default=1.8,
                        help="RTSP microphone software gain multiplier (default: 1.8)")
    args = parser.parse_args()

    camera_ip = args.camera_ip
    if not camera_ip:
        camera_ip = select_camera_via_ws_discovery(interactive=True)

    api_key = args.api_key or get_gemini_api_key()
    bridge = GeminiLiveBridge(
        camera_ip=camera_ip,
        api_key=api_key,
        live_model=args.live_model,
        voice_name=args.voice,
        vad_threshold=args.vad_threshold,
        vad_barge_threshold=args.vad_barge_threshold,
        vad_silence_s=args.vad_silence_s,
        vad_consecutive_frames=args.vad_consecutive_frames,
        mic_preamp=args.mic_preamp
    )

    sig_count = 0
    def handle_sig(sig, frame):
        nonlocal sig_count
        sig_count += 1
        logger.info("Shutting down Gemini Live Voice Bridge...")
        bridge.stop()
        if sig_count >= 2:
            os._exit(0)

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    try:
        asyncio.run(bridge.run_session())
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        bridge.stop()


if __name__ == "__main__":
    main()
