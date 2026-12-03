#!/usr/bin/env python3
"""Isolated Claude.ai native bidirectional Voice Mode -> CamXposed audio bridge."""
from __future__ import annotations
import argparse, asyncio, base64, glob, logging, os, queue, signal, socket, sqlite3, sys, threading, time
from pathlib import Path
from typing import Optional
from urllib.parse import quote
import av
try:
    import audioop
except ImportError:
    try: import audioop_lts as audioop
    except ImportError: audioop = None
try:
    from playwright.async_api import async_playwright
except ImportError as exc:
    raise SystemExit("Claude Voice requires Playwright. Install requirements.txt and run python -m playwright install chromium.") from exc

LOG = logging.getLogger("camxposed.claude")
logging.basicConfig(level=os.getenv("CAMXPOSED_CLAUDE_LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s [%(levelname)s] [Claude Voice] %(message)s", stream=sys.stdout)
ENGINE_PATH = Path(__file__).with_name("claude_voice_engine.js")
DEFAULT_MODEL = os.getenv("CLAUDE_VOICE_MODEL", "claude-haiku-4-5-20251001")
DEFAULT_VOICE = os.getenv("CLAUDE_VOICE", "buttery")
DEFAULT_LANGUAGE = os.getenv("CLAUDE_LANGUAGE", "en")
SPEAKER_PORT = 28772

def discover_firefox_profiles() -> list[Path]:
    roots = [Path.home()/".mozilla/firefox", Path.home()/"snap/firefox/common/.mozilla/firefox"]
    return list(dict.fromkeys(p for root in roots if root.is_dir() for p in root.glob("*") if (p/"cookies.sqlite").is_file()))

def read_firefox_claude_cookies(profile: Path) -> tuple[list[dict], dict[str, str]]:
    db = profile/"cookies.sqlite"
    if not db.is_file(): raise RuntimeError(f"No cookies.sqlite in Firefox profile: {profile}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    try:
        rows = conn.execute("""SELECT host,name,value,path,expiry,isSecure,isHttpOnly,sameSite
                               FROM moz_cookies WHERE host LIKE '%claude.ai%' ORDER BY host,name""").fetchall()
    finally: conn.close()
    cookies, values = [], {}
    for host,name,value,path,expiry,secure,http_only,same_site in rows:
        if not host or not (host == "claude.ai" or host.endswith(".claude.ai")): continue
        domain = host.lstrip(".")
        item = {"name":name,"value":value,"domain":domain if not host.startswith(".") else "."+domain,
                "path":path or "/", "secure":bool(secure), "httpOnly":bool(http_only),
                "sameSite":{0:"Lax",1:"Lax",2:"Strict"}.get(same_site,"Lax")}
        if expiry and int(expiry)>0: item["expires"]=int(expiry)
        cookies.append(item); values[name]=value
    if not any(n=="sessionKey" or n.startswith("sessionKey.") for n in values):
        raise RuntimeError(f"No Claude sessionKey cookie in Firefox profile {profile.name}; sign in to claude.ai in Firefox.")
    return cookies, values

def choose_firefox_profile(requested: Optional[str]) -> Path:
    requested = requested or os.getenv("CAMXPOSED_CLAUDE_FIREFOX_PROFILE","").strip()
    if requested:
        p=Path(requested).expanduser()
        if not p.is_dir(): raise RuntimeError(f"Firefox profile does not exist: {p}")
        read_firefox_claude_cookies(p); return p
    usable=[]
    for p in discover_firefox_profiles():
        try: read_firefox_claude_cookies(p); usable.append(p)
        except Exception: pass
    if not usable: raise RuntimeError("No Firefox profile with a Claude session found. Sign in to claude.ai in Firefox first.")
    if len(usable)==1 or not sys.stdin.isatty():
        LOG.info("Using Firefox profile %s",usable[0].name); return usable[0]
    print("Claude.ai Firefox profiles:")
    for i,p in enumerate(usable,1): print(f" [{i}] {p.name}")
    choice=input(f"Select profile [1-{len(usable)}] (default 1): ").strip()
    return usable[int(choice)-1] if choice.isdigit() and 1<=int(choice)<=len(usable) else usable[0]

def camera_rtsp_url(ip: str) -> str:
    explicit=os.getenv("CAMXPOSED_RTSP_URL","").strip()
    if explicit: return explicit
    user=os.getenv("CAMXPOSED_ONVIF_USER","admin"); password=os.getenv("CAMXPOSED_ONVIF_PASS","")
    return f"rtsp://{quote(user,safe='')}:{quote(password,safe='')}@{ip}:554/ch0_0.264"

class CameraMic:
    """Continuously decode camera RTSP audio and queue 20 ms 16 kHz PCM16 frames."""
    def __init__(self,url:str):
        self.url=url; self.frames:queue.Queue[bytes]=queue.Queue(maxsize=160); self.running=True
        self.thread=threading.Thread(target=self._worker,daemon=True,name="claude-camera-mic"); self.thread.start()
    def _put(self,raw:bytes):
        while len(raw)>=640:
            packet,raw=raw[:640],raw[640:]
            try:self.frames.put_nowait(packet)
            except queue.Full:
                try:self.frames.get_nowait()
                except queue.Empty:pass
                try:self.frames.put_nowait(packet)
                except queue.Full:pass
    def _worker(self):
        while self.running:
            container=None
            try:
                LOG.info("Opening RTSP microphone at %s",self.url.split("@")[-1])
                container=av.open(self.url,options={"rtsp_transport":"tcp","allowed_media_types":"audio","buffer_size":"102400","fflags":"nobuffer","flags":"low_delay"})
                stream=next((s for s in container.streams if s.type=="audio"),None)
                if stream is None: raise RuntimeError("RTSP stream has no audio track")
                resampler=av.AudioResampler(format="s16",layout="mono",rate=16000); pending=bytearray()
                LOG.info("Camera microphone active: 16 kHz PCM16 mono.")
                for frame in container.decode(stream):
                    if not self.running: break
                    for out in resampler.resample(frame):
                        raw=out.to_ndarray().tobytes()
                        if audioop is not None:
                            try:raw=audioop.mul(raw,2,float(os.getenv("CAMXPOSED_CLAUDE_MIC_GAIN","1.8")))
                            except Exception:pass
                        pending.extend(raw)
                        while len(pending)>=640:self._put(bytes(pending[:640]));del pending[:640]
            except Exception as e:
                if self.running:LOG.warning("RTSP mic error: %s; retrying in 2s",e);time.sleep(2)
            finally:
                if container:
                    try:container.close()
                    except Exception:pass
    def read(self,timeout=.1):
        try:return self.frames.get(timeout=timeout)
        except queue.Empty:return None
    def close(self):self.running=False

class CameraSpeaker:
    """PCM16 16 kHz -> G.711 A-law 8 kHz -> Anyka TCP speaker."""
    def __init__(self,ip):
        self.ip=ip;self.lock=threading.Lock();self.buffer=bytearray();self.sock=None;self.running=True
        self.last_data=0.;self.resample_state=None
        self.thread=threading.Thread(target=self._worker,daemon=True,name="claude-camera-speaker");self.thread.start()
    def enqueue(self,pcm):
        if not pcm or audioop is None:return
        try:
            out,self.resample_state=audioop.ratecv(pcm,2,1,16000,8000,self.resample_state)
            alaw=audioop.lin2alaw(out,2)
            with self.lock:
                self.buffer.extend(alaw)
                if len(self.buffer)>4000:del self.buffer[:-4000]
                self.last_data=time.monotonic()
        except Exception as e:LOG.warning("Speaker conversion failed: %s",e)
    def interrupt(self,reason="barge-in"):
        with self.lock:
            self.buffer.clear();sock,self.sock=self.sock,None
        if sock:
            try:sock.shutdown(socket.SHUT_RDWR)
            except OSError:pass
            try:sock.close()
            except OSError:pass
        LOG.info("Speaker playback stopped (%s)",reason)
    def _connect(self):
        try:
            s=socket.create_connection((self.ip,SPEAKER_PORT),timeout=2);s.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
            with self.lock:self.sock=s
            LOG.info("Connected to camera speaker TCP %d",SPEAKER_PORT);return True
        except OSError as e:LOG.warning("Camera speaker unavailable: %s",e);return False
    def _worker(self):
        next_send=time.monotonic()
        while self.running:
            packet=None
            with self.lock:
                if len(self.buffer)>=160:packet=bytes(self.buffer[:160]);del self.buffer[:160]
                elif self.sock and not self.buffer and time.monotonic()-self.last_data>.5:
                    s,self.sock=self.sock,None
                    try:s.close()
                    except Exception:pass
            if packet:
                with self.lock:connected=self.sock is not None
                if not connected and not self._connect():time.sleep(.25);continue
                delay=next_send-time.monotonic()
                if delay>0:time.sleep(delay)
                with self.lock:s=self.sock
                try:
                    if s:s.sendall(packet);next_send=max(time.monotonic(),next_send+.020)
                except OSError as e:LOG.warning("Speaker write failed: %s",e);self.interrupt("socket error")
            else:time.sleep(.005)
    def close(self):
        self.running=False;self.interrupt("shutdown")

class ClaudeVoiceBridge:
    def __init__(self,ip,profile,voice,model,language):
        self.ip,self.profile,self.voice,self.model,self.language=ip,profile,voice,model,language
        self.mic=None;self.speaker=CameraSpeaker(ip);self.page=None;self.running=True;self.socket_closed=None
    async def _event(self,payload):
        kind=payload.get("type")
        if kind=="audio":
            try:self.speaker.enqueue(base64.b64decode(payload.get("data","")))
            except Exception:LOG.debug("Invalid audio packet")
        elif kind=="ready":LOG.info("Claude native Voice Mode connected.")
        elif kind=="closed":
            LOG.warning("Claude WebSocket closed: code=%s reason=%s",payload.get("code"),payload.get("reason",""))
            if self.socket_closed:self.socket_closed.set()
        elif kind=="error":raise RuntimeError(payload.get("message","Claude voice startup failed"))
        elif kind=="ws":
            msg=payload.get("message") or {}; typ=msg.get("type")
            if typ=="transcript_interim":
                text=str(msg.get("text","")).strip()
                if text:LOG.info("You: %s",text)
            elif typ=="server_interrupt":self.speaker.interrupt("Claude server barge-in")
            elif typ=="playback_start":LOG.info("Claude speaking…")
            elif typ=="transcription_start":LOG.info("Listening…")
            elif typ=="error":LOG.error("Claude voice error: %s",str(msg)[:400])
            elif typ=="message_sse":
                ev=msg.get("event") or {}
                if ev.get("type")=="content_block_delta":
                    d=(ev.get("data") or {}).get("delta") or {}
                    if d.get("type")=="text_delta" and d.get("text"):print(d["text"],end="",flush=True)
                elif ev.get("type")=="message_stop":print("",flush=True)
        elif kind=="status":LOG.info("%s",payload.get("message",""))
    async def run(self):
        if audioop is None:raise RuntimeError("Python audioop support missing; install audioop-lts on Python 3.13+.")
        if not ENGINE_PATH.is_file():raise RuntimeError(f"Missing {ENGINE_PATH}")
        cookies,values=read_firefox_claude_cookies(self.profile);org=values.get("lastActiveOrg","")
        self.socket_closed=asyncio.Event()
        async with async_playwright() as p:
            try:browser=await p.chromium.launch(headless=True)
            except Exception as e:raise RuntimeError("Playwright Chromium missing. Run: python -m playwright install chromium") from e
            context=await browser.new_context()
            await context.add_cookies(cookies)
            page=await context.new_page();self.page=page
            await page.expose_function("camxposedClaudeReport",self._event)
            try:
                LOG.info("Opening claude.ai using imported Firefox cookies (secrets are not logged).")
                response=await page.goto("https://claude.ai/",wait_until="domcontentloaded",timeout=60000)
                if response and response.status>=400:raise RuntimeError(f"claude.ai returned HTTP {response.status}")
                await page.wait_for_timeout(2500)
                auth=await page.evaluate("""async()=>{const r=await fetch('/api/organizations',{credentials:'include'});if(!r.ok)return {status:r.status};return {status:r.status,orgs:await r.json()}}""")
                if auth.get("status")!=200:raise RuntimeError(f"Firefox Claude session rejected (organizations HTTP {auth.get('status')}). Refresh claude.ai login in Firefox.")
                if not org:
                    orgrow=next((x for x in (auth.get("orgs") or []) if x.get("uuid")),None)
                    org=orgrow.get("uuid","") if orgrow else ""
                if not org:raise RuntimeError("Could not determine Claude organization UUID.")
                LOG.info("Claude account authenticated; organization selected.")
                await page.evaluate(ENGINE_PATH.read_text(encoding="utf-8"))
                cfg={"org":org,"voice":self.voice,"model":self.model,"language":self.language,
                     "timezone":os.getenv("TZ","Asia/Kolkata"),"instructions":self._instructions()}
                started=await page.evaluate("""async cfg=>{if(!window.__camxposedClaudeVoice)throw new Error('voice engine missing');return await window.__camxposedClaudeVoice.start(cfg)}""",cfg)
                LOG.info("Claude conversation created: %s",started.get("conversationId","active"))
                self.mic=CameraMic(camera_rtsp_url(self.ip))
                LOG.info("Camera RTSP mic -> Claude Voice -> camera speaker. Ctrl+C to stop.")
                while self.running:
                    if self.socket_closed.is_set():
                        raise RuntimeError("Claude Voice WebSocket closed; restart the bridge after checking the Claude session and logs.")
                    chunk=await asyncio.to_thread(self.mic.read,.1)
                    if chunk:
                        b64=base64.b64encode(chunk).decode("ascii")
                        await page.evaluate("(b)=>window.__camxposedClaudeVoice.sendPcm(b)",b64)
            finally:
                if self.mic:self.mic.close()
                self.speaker.close()
                try:await page.evaluate("window.__camxposedClaudeVoice?.stop?.()")
                except Exception:pass
                await context.close();await browser.close()
    @staticmethod
    def _instructions():
        return """You are the live voice assistant connected to the user's physical CamXposed IP camera.
Speak naturally. Use the user's connected CamXposed MCP tools for camera actions.
When asked to find any object or person in the room, use spawn_subagent; never search manually with camera_observe or camera_move.
For a simple directional movement request use camera_move at speed 8 for about 800 ms.
Use camera_observe only to describe what is directly in front of the lens when asked what the camera sees.
Use camera_speak only when explicitly asked to speak or announce through the camera speaker.
Never claim an action succeeded unless the camera tool confirms it. If CamXposed tools are unavailable in this Claude conversation, say so clearly.
Keep ordinary conversation in your own voice. The user may interrupt; stop speaking immediately when interrupted."""
    def stop(self):
        self.running=False
        if self.mic:self.mic.close()
        self.speaker.interrupt("shutdown")

def main():
    parser=argparse.ArgumentParser(description="CamXposed Claude native Voice Mode bridge")
    parser.add_argument("--camera-ip",default=os.getenv("CAMXPOSED_CAMERA_IP"))
    parser.add_argument("--firefox-profile",default=None)
    parser.add_argument("--voice",default=DEFAULT_VOICE)
    parser.add_argument("--model",default=DEFAULT_MODEL)
    parser.add_argument("--language",default=DEFAULT_LANGUAGE)
    args=parser.parse_args()
    if not args.camera_ip:raise SystemExit("Pass --camera-ip or set CAMXPOSED_CAMERA_IP.")
    profile=choose_firefox_profile(args.firefox_profile)
    bridge=ClaudeVoiceBridge(args.camera_ip,profile,args.voice,args.model,args.language)
    def stop(_sig,_frame):bridge.stop();raise KeyboardInterrupt
    signal.signal(signal.SIGINT,stop);signal.signal(signal.SIGTERM,stop)
    try:asyncio.run(bridge.run())
    except KeyboardInterrupt:LOG.info("Claude Voice bridge stopped.")
    finally:bridge.stop()
    return 0
if __name__=="__main__":raise SystemExit(main())
