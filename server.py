#!/usr/bin/env python3
"""
DVD playback service.

For each session it:
  1. downloads (and caches) the ISO from an allow-listed https host,
  2. starts a virtual X display (Xvfb) and a PulseAudio null sink,
  3. runs mpv on dvdnav:// (libdvdnav drives menus and buttons),
  4. captures screen + audio with ffmpeg and publishes to MediaMTX (RTSP),
  5. relays remote-control commands from the browser to mpv's IPC socket.

Run:  uvicorn server:app --host 127.0.0.1 --port 8000
"""
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

log = logging.getLogger("dvd")
logging.basicConfig(level=logging.INFO)

SECRET = os.environ["DVD_SECRET"].encode()
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("DVD_ALLOWED_HOSTS", "").split(",") if h.strip()}
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("DVD_ALLOWED_ORIGINS", "").split(",") if o.strip()]
CACHE_DIR = Path(os.environ.get("DVD_CACHE_DIR", "/var/cache/dvdplayer"))
MAX_SESSIONS = int(os.environ.get("DVD_MAX_SESSIONS", "2"))
MAX_ISO_BYTES = int(float(os.environ.get("DVD_MAX_ISO_GB", "9")) * 1024 ** 3)
SESSION_MAX_S = int(os.environ.get("DVD_SESSION_MAX_MIN", "180")) * 60
NO_CLIENT_GRACE_S = 60
RTSP_BASE = os.environ.get("DVD_RTSP_BASE", "rtsp://127.0.0.1:8554")
VLC_BIN = os.environ.get("DVD_VLC", "cvlc")  # VLC still supports DVD menus; mpv no longer does
VLC_VOUT = os.environ.get("DVD_VLC_VOUT", "xcb_x11")  # plain software X11 output; works on Xvfb
FPS = int(os.environ.get("DVD_FPS", "25"))
X264_PRESET = os.environ.get("DVD_X264_PRESET", "ultrafast")  # lowest CPU / latency
BITRATE = os.environ.get("DVD_BITRATE", "2000k")
ASPECT = os.environ.get("DVD_ASPECT", "")  # e.g. "16:9" stretches 4:3 discs to fill the frame (distorts)
HOVER = bool(os.environ.get("DVD_HOVER"))  # forward mouse-move events (extra CPU; off by default)
DEBUG = bool(os.environ.get("DVD_DEBUG"))
W, H = 960, 540

CACHE_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="DVD playback service")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

SESSIONS: dict[str, "Session"] = {}
USED_JTI: dict[str, float] = {}
DISPLAYS: set[int] = set()
DOWNLOAD_LOCKS: dict[str, asyncio.Lock] = {}


# ---------------------------------------------------------------- auth

def verify_token(tok: str):
    """Token format (made by the WordPress plugin): base64url(json).hex(hmac_sha256)."""
    try:
        body, sig = tok.split(".")
        good = hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if data["exp"] < time.time():
            return None
        return data
    except Exception:
        return None


def check_src(url: str):
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host:
        raise HTTPException(400, "Source must be an https URL.")
    if host not in ALLOWED_HOSTS:
        raise HTTPException(403, "Source host is not allowed.")
    try:
        infos = socket.getaddrinfo(host, u.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise HTTPException(400, "Source host does not resolve.")
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise HTTPException(403, "Source host resolves to a non-public address.")


# ---------------------------------------------------------------- ISO cache

async def fetch_iso(url: str, sess: "Session") -> Path:
    name = hashlib.sha256(url.encode()).hexdigest()
    final = CACHE_DIR / f"{name}.iso"
    lock = DOWNLOAD_LOCKS.setdefault(name, asyncio.Lock())
    async with lock:
        if final.exists():
            sess.progress = 1.0
            return final
        part = CACHE_DIR / f"{name}.part"
        try:
            # Redirects are off on purpose: they could point at internal hosts.
            async with httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(30, read=60)) as c:
                async with c.stream("GET", url) as r:
                    if r.status_code != 200:
                        raise RuntimeError(f"Disc image download failed (HTTP {r.status_code}).")
                    total = int(r.headers.get("content-length", 0))
                    if total and total > MAX_ISO_BYTES:
                        raise RuntimeError("Disc image is larger than the allowed maximum.")
                    done = 0
                    with open(part, "wb") as f:
                        async for chunk in r.aiter_bytes(1 << 20):
                            done += len(chunk)
                            if done > MAX_ISO_BYTES:
                                raise RuntimeError("Disc image is larger than the allowed maximum.")
                            f.write(chunk)
                            if total:
                                sess.progress = done / total
            os.replace(part, final)
            return final
        finally:
            if part.exists():
                part.unlink(missing_ok=True)


# ---------------------------------------------------------------- session

async def run_out(*args, env=None) -> str:
    p = await asyncio.create_subprocess_exec(
        *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await p.communicate()
    if p.returncode != 0:
        raise RuntimeError(f"{args[0]} failed: {err.decode(errors='ignore')[:200]}")
    return out.decode()


class Session:
    def __init__(self, src: str):
        self.sid = secrets.token_urlsafe(12)
        self.key = secrets.token_urlsafe(24)
        self.src = src
        self.status = "queued"
        self.progress = 0.0
        self.error = None
        self.created = time.time()
        self.last_client = time.time()
        self.clients = 0
        self.procs: list[asyncio.subprocess.Process] = []
        self.display = None
        self.sink = None
        self.pulse_module = None
        self.sock = f"/tmp/dvd-{self.sid}.sock"
        self.task: asyncio.Task | None = None

    # -- lifecycle
    async def run(self):
        try:
            self.status = "downloading"
            iso = await fetch_iso(self.src, self)
            self.status = "starting"
            await self.launch(iso)
            self.last_client = time.time()
            self.status = "ready"
            while True:
                await asyncio.sleep(2)
                if any(p.returncode is not None for p in self.procs):
                    log.info("session %s: a child process exited", self.sid)
                    break
                if time.time() - self.created > SESSION_MAX_S:
                    break
                if self.clients == 0 and time.time() - self.last_client > NO_CLIENT_GRACE_S:
                    break
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            log.exception("session %s failed", self.sid)
            self.status = "error"
            self.error = str(e)[:200]
        finally:
            await self.cleanup()
            if self.status != "error":
                self.status = "ended"
            asyncio.get_running_loop().call_later(30, SESSIONS.pop, self.sid, None)

    def spawn(self, *args, env=None):
        return asyncio.create_subprocess_exec(
            *args,
            env=env,
            stdout=None if DEBUG else asyncio.subprocess.DEVNULL,
            stderr=None if DEBUG else asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )

    async def launch(self, iso: Path):
        d = next(n for n in range(100, 200) if n not in DISPLAYS)
        DISPLAYS.add(d)
        self.display = d
        env = dict(os.environ, DISPLAY=f":{d}")

        self.procs.append(await self.spawn("Xvfb", f":{d}", "-screen", "0", f"{W}x{H}x24", "-nolisten", "tcp"))
        for _ in range(50):
            if os.path.exists(f"/tmp/.X11-unix/X{d}"):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Virtual display did not start.")

        # A window manager gives VLC working fullscreen and keyboard focus.
        self.procs.append(await self.spawn("openbox", "--sm-disable", env=env))
        await asyncio.sleep(0.5)

        self.sink = f"dvd{d}"
        self.pulse_module = (await run_out("pactl", "load-module", "module-null-sink", f"sink_name={self.sink}")).strip()

        self.env = dict(env, PULSE_SINK=self.sink)
        vlc_args = [
            VLC_BIN, f"dvd://{iso}",
            "--fullscreen", "--no-video-title-show", "--no-osd",
            "--avcodec-hw=none", "--deinterlace=0",
            "--aout=pulse", f"--vout={VLC_VOUT}",
        ]
        if ASPECT:
            vlc_args.append(f"--aspect-ratio={ASPECT}")
        self.procs.append(await self.spawn(*vlc_args, env=self.env))
        self.win = None
        for _ in range(150):
            if self.procs[-1].returncode is not None:
                raise RuntimeError("VLC exited at startup (run it by hand to see why).")
            code, out = await self.xdo_out("search", "--onlyvisible", "--class", "vlc")
            if code == 0 and out.split():
                self.win = out.split()[0]
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("VLC window did not appear (is xdotool installed?).")

        self.procs.append(
            await self.spawn(
                "ffmpeg", "-loglevel", "error", "-nostdin", "-fflags", "nobuffer",
                "-thread_queue_size", "64", "-f", "x11grab", "-draw_mouse", "0",
                "-framerate", str(FPS), "-video_size", f"{W}x{H}", "-i", f":{d}",
                "-thread_queue_size", "64", "-f", "pulse", "-i", f"{self.sink}.monitor",
                "-c:v", "libx264", "-preset", X264_PRESET, "-tune", "zerolatency",
                "-profile:v", "baseline", "-pix_fmt", "yuv420p", "-bf", "0", "-g", str(FPS * 2),
                "-b:v", BITRATE, "-maxrate", BITRATE, "-bufsize", "500k",
                "-c:a", "libopus", "-ar", "48000", "-ac", "2", "-b:a", "96k",
                "-f", "rtsp", "-rtsp_transport", "tcp", f"{RTSP_BASE}/{self.sid}",
                env=env,
            )
        )
        await asyncio.sleep(1.5)

    async def cleanup(self):
        for p in reversed(self.procs):
            if p.returncode is None:
                try:
                    p.terminate()
                    await asyncio.wait_for(p.wait(), 3)
                except Exception:  # noqa: BLE001
                    try:
                        p.kill()
                    except ProcessLookupError:
                        pass
        self.procs.clear()
        if self.pulse_module:
            try:
                await run_out("pactl", "unload-module", self.pulse_module)
            except Exception:  # noqa: BLE001
                pass
        try:
            os.unlink(self.sock)
        except FileNotFoundError:
            pass
        if self.display is not None:
            DISPLAYS.discard(self.display)

    # -- control
    async def xdo_out(self, *args):
        """Run xdotool against this session's virtual display; returns (exit code, stdout)."""
        p = await asyncio.create_subprocess_exec(
            "xdotool", *args, env=self.env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await p.communicate()
        return p.returncode, out.decode(errors="ignore")

    async def xdo(self, *args) -> int:
        return (await self.xdo_out(*args))[0]

    async def press(self, key: str):
        """Focus VLC's window, then send it a keystroke (VLC default hotkeys)."""
        if self.win:
            await self.xdo("windowfocus", self.win, "key", "--clearmodifiers", key)
        else:
            await self.xdo("search", "--onlyvisible", "--class", "vlc",
                           "windowfocus", "key", "--clearmodifiers", key)

    async def handle(self, m: dict):
        c = m.get("cmd")
        keys = {
            "up": "Up", "down": "Down", "left": "Left", "right": "Right",
            "select": "Return",
            "menu": "shift+m", "back": "shift+m",
            "pause": "space",
            "next": "n", "prevchapter": "p",
            "audio": "b", "sub": "v",
        }
        if c in keys:
            await self.press(keys[c])
        elif c == "click" or (c == "move" and HOVER):
            x = int(max(0.0, min(1.0, float(m["fx"]))) * W)
            y = int(max(0.0, min(1.0, float(m["fy"]))) * H)
            if c == "click":
                await self.xdo("mousemove", str(x), str(y), "click", "1")
            else:
                await self.xdo("mousemove", str(x), str(y))


def get_session(sid: str, key: str) -> Session:
    s = SESSIONS.get(sid)
    if not s or not hmac.compare_digest(s.key, key):
        raise HTTPException(404, "No such session.")
    return s


# ---------------------------------------------------------------- API

@app.post("/api/session")
async def create_session(authorization: str = Header("")):
    tok = verify_token(authorization.removeprefix("Bearer ").strip())
    if not tok:
        raise HTTPException(401, "Invalid or expired token.")
    now = time.time()
    for j in [j for j, e in USED_JTI.items() if e < now]:
        USED_JTI.pop(j, None)
    if tok["jti"] in USED_JTI:
        raise HTTPException(401, "Token already used.")
    USED_JTI[tok["jti"]] = tok["exp"]

    check_src(tok["src"])
    live = [s for s in SESSIONS.values() if s.status in ("queued", "downloading", "starting", "ready")]
    if len(live) >= MAX_SESSIONS:
        raise HTTPException(503, "The player is busy. Try again in a few minutes.")

    s = Session(tok["src"])
    SESSIONS[s.sid] = s
    s.task = asyncio.create_task(s.run())
    return {"sid": s.sid, "key": s.key}


@app.get("/api/session/{sid}")
async def session_status(sid: str, key: str = Query(...)):
    s = get_session(sid, key)
    return {"status": s.status, "progress": round(s.progress, 3), "error": s.error}


@app.delete("/api/session/{sid}")
async def stop_session(sid: str, key: str = Query(...)):
    s = get_session(sid, key)
    if s.task:
        s.task.cancel()
    return {"ok": True}


@app.websocket("/ws/{sid}")
async def ws_control(ws: WebSocket, sid: str, key: str = Query(...)):
    s = SESSIONS.get(sid)
    if not s or not hmac.compare_digest(s.key, key):
        await ws.close(code=4404)
        return
    await ws.accept()
    s.clients += 1
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            try:
                await s.handle(msg)
            except (OSError, KeyError, ValueError):
                pass
    except (WebSocketDisconnect, json.JSONDecodeError):
        pass
    finally:
        s.clients -= 1
        s.last_client = time.time()
