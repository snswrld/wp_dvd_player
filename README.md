# DVD ISO Player

Plays a DVD-Video ISO, **including its menus**, inside a WordPress page. A server on your VPS runs a real DVD player, and the browser watches and controls it remotely.

> **Status:** the pipeline has been brought up step by step on a Debian 12 VPS. Video, signalling and menu rendering have been exercised. Audio, menu clicking and the control latency after the latest tuning have **not** been confirmed, so treat the "Known limitations" section as live.

---

## 1. Architecture

```
                         ┌──────────────────────── VPS (Debian 12) ────────────────────────┐
 WordPress site          │                                                                  │
 ┌──────────────┐        │   nginx :443  (TLS via certbot)                                  │
 │ [dvd_player] │        │    ├─ /api/*  ─► FastAPI/uvicorn 127.0.0.1:8000 ──┐              │
 │  plugin      │ token  │    ├─ /ws/*   ─► same (WebSocket controls)         │ per session: │
 │  REST API    │◄──────►│    └─ /whep/* ─► MediaMTX 127.0.0.1:8889          │              │
 └──────┬───────┘        │                      ▲  WebRTC signalling         ▼              │
        │ page loads     │                      │                 ┌─ Xvfb :N (960x540)      │
        ▼                │             RTSP 127.0.0.1:8554        ├─ openbox (window mgr)   │
   Browser ──────────────┤                      ▲                 ├─ VLC  dvd://<iso>       │
   │  WebRTC media ──────┼──► UDP/TCP 8189 ─────┘                 │   (libdvdnav menus)     │
   │  (video + audio)    │                      ▲                 ├─ PulseAudio null sink   │
   │  WebSocket keys ────┼──────────────────────┼── xdotool ─────►│                          │
   │                     │                      └──────── ffmpeg ◄┘ x11grab + pulse → H.264/Opus
   │                     │                                                                  │
   │                     │   ISO cache: /var/cache/dvdplayer  ◄── HTTPS download ── S3 bucket
   └─────────────────────┴──────────────────────────────────────────────────────────────────┘
```

**Flow**

1. The shortcode renders the player. WordPress signs the disc URL (HMAC, salted with the site's auth salt).
2. On **Play disc**, the browser asks WordPress (REST) for a **short-lived, single-use token**. The token is signed with the shared secret.
3. The browser sends the token to the VPS (`POST /api/session`). The service checks the signature, expiry, one-time use, the **allowed-host list** and that the host resolves to a public address.
4. The service downloads the ISO into the cache (first play only), then starts a private session: a virtual display, a window manager, VLC playing the disc, an audio sink and an ffmpeg capture publishing to MediaMTX.
5. The browser connects video and audio over **WebRTC (WHEP)** and opens a **WebSocket** for remote-control commands.
6. Button presses and keystrokes travel over the WebSocket and the service injects them into VLC's window with `xdotool`.

Every viewer gets an independent session; there is no shared playback.

### Why VLC and not mpv

The original design used mpv's `libdvdnav` support. Current mpv builds report **"DVD menu support has been removed"**, so mpv can play titles but cannot run menus. VLC's `dvd://` input still drives the disc's navigation engine, so it is used instead.

---

## 2. Components and tools

| Component | Tool / version seen | Role |
|---|---|---|
| OS | Debian 12 | Host |
| WordPress plugin | PHP ≥ 7.4, WP REST API | Shortcode, settings, signed tokens, front-end player |
| Playback service | Python 3.11, FastAPI, uvicorn, httpx | Auth, ISO fetch and cache, session lifecycle, control relay |
| DVD player | VLC 3.0.x (`cvlc`, `xcb_x11` output) | Plays the ISO and runs menu logic |
| Virtual display | Xvfb, openbox | Off-screen screen for VLC; the window manager gives fullscreen and focus |
| Input | xdotool | Sends keys and mouse clicks to VLC's window |
| Audio | PulseAudio (system-user instance) | One null sink per session, captured by ffmpeg |
| Capture/encode | ffmpeg (x11grab, pulse, libx264, libopus) | Screen + audio → H.264 baseline + Opus |
| Media server | MediaMTX v1.22.x | RTSP ingest, WebRTC (WHEP) out |
| Reverse proxy / TLS | nginx 1.22 + certbot | HTTPS for `/api`, `/ws`, `/whep` |
| Disc storage | S3 (public-read object, ACLs enabled) | Source of the ISO; only the VPS downloads from it |

### Repository layout

```
dvd-iso-player/                 WordPress plugin (zip this folder and upload)
├── dvd-iso-player.php
└── assets/
    ├── player.js
    └── player.css
dvd-playback-service/           goes on the VPS
├── server.py
├── requirements.txt
└── mediamtx.yml
README.md
```

---

## 3. Deployment values (this install)

| Item | Value |
|---|---|
| Playback hostname | `dvd.senseworldindustries.live` (A record → `52.89.116.67`) |
| WordPress site | `https://curated-crap.com` (use the exact origin visitors load) |
| ISO URL | `https://meadowrun-us-west-2-243727611935.s3.us-west-2.amazonaws.com/media_disease.iso` |
| Allowed ISO host | `meadowrun-us-west-2-243727611935.s3.us-west-2.amazonaws.com` |
| Service user / paths | user `dvd`, `/opt/dvdplayer`, cache `/var/cache/dvdplayer` |

Secrets are not recorded here. Generate one with `openssl rand -hex 32` and use the **same** value in WordPress and in `DVD_SECRET`.

---

## 4. Installation

### 4.1 Prerequisites

- A static public IP (Elastic IP on EC2, static IP on Lightsail) so addresses survive reboots.
- DNS: an **A record** for the playback hostname pointing at that IP. Do not reuse a hostname that already serves other paths such as `/api`.
- **Provider firewall** (Lightsail: instance → Networking → IPv4 Firewall; EC2: security group):

  | Port | Protocol | Purpose |
  |---|---|---|
  | 80, 443 | TCP | nginx, certificate issuance |
  | **8189** | **UDP** | WebRTC media |
  | **8189** | **TCP** | WebRTC media fallback |

  Also check the OS firewall: `sudo ufw status` (allow 8189/tcp and 8189/udp if ufw is active).

### 4.2 System packages

```bash
sudo apt update
sudo apt install ffmpeg xvfb openbox xdotool x11-utils \
  pulseaudio pulseaudio-utils \
  vlc-bin vlc-plugin-base vlc-plugin-video-output \
  python3-venv python3-pip \
  nginx certbot python3-certbot-nginx curl ca-certificates
```

- `vlc-plugin-video-output` is required. Without it VLC logs "no vout window modules" and never opens a window.
- If sound is missing later, `sudo apt install vlc` installs every VLC plugin package (it is heavier because it adds the GUI).
- Do **not** install or start Caddy if nginx already owns ports 80/443.

Create the service user and folders:

```bash
sudo useradd -r -m -d /opt/dvdplayer dvd
sudo mkdir -p /var/cache/dvdplayer
sudo chown dvd:dvd /var/cache/dvdplayer && sudo chmod 750 /var/cache/dvdplayer
```

### 4.3 Playback service (Python)

Debian 12 blocks system-wide `pip`, so use a virtual environment:

```bash
sudo cp dvd-playback-service/server.py dvd-playback-service/requirements.txt /opt/dvdplayer/
sudo -u dvd python3 -m venv /opt/dvdplayer/venv
sudo -u dvd /opt/dvdplayer/venv/bin/pip install -r /opt/dvdplayer/requirements.txt
```

### 4.4 MediaMTX

It is not in apt. Download the `linux_amd64` (or `arm64`) tarball from the project's GitHub releases: 
https://github.com/bluenviron/mediamtx

```bash
cd /tmp
tar xzf mediamtx_*_linux_amd64.tar.gz mediamtx
sudo install -m 755 -o root -g root mediamtx /usr/local/bin/mediamtx
sudo cp dvd-playback-service/mediamtx.yml /etc/mediamtx.yml
sudo chmod 644 /etc/mediamtx.yml
```

Edit `/etc/mediamtx.yml`:

- `webrtcAllowOrigins`: your WordPress origin (e.g. `['https://curated-crap.com']`).
- `webrtcAdditionalHosts`: the VPS public IP. **Required**, otherwise MediaMTX advertises only its private address and the connection times out.

> The binary must be executable by the `dvd` user. A systemd status of `203/EXEC` means it is missing or not `chmod 755`.

### 4.5 systemd units

`/etc/systemd/system/dvd-pulse.service`

```ini
[Unit]
Description=PulseAudio for DVD sessions
[Service]
User=dvd
RuntimeDirectory=dvd
RuntimeDirectoryPreserve=yes
Environment=XDG_RUNTIME_DIR=/run/dvd
ExecStart=/usr/bin/pulseaudio -n --daemonize=no --exit-idle-time=-1 --load=module-native-protocol-unix
Restart=always
[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/mediamtx.service`

```ini
[Unit]
Description=MediaMTX
[Service]
User=dvd
ExecStart=/usr/local/bin/mediamtx /etc/mediamtx.yml
Restart=always
[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/dvd-service.service`

```ini
[Unit]
Description=DVD playback service
After=dvd-pulse.service mediamtx.service
Requires=dvd-pulse.service
[Service]
User=dvd
WorkingDirectory=/opt/dvdplayer
Environment=XDG_RUNTIME_DIR=/run/dvd
Environment=DVD_SECRET=PASTE_THE_HEX_SECRET
Environment=DVD_ALLOWED_HOSTS=meadowrun-us-west-2-243727611935.s3.us-west-2.amazonaws.com
Environment=DVD_ALLOWED_ORIGINS=https://curated-crap.com
ExecStart=/opt/dvdplayer/venv/bin/uvicorn server:app --host 127.0.0.1 --port 8000
Restart=always
[Install]
WantedBy=multi-user.target
```

Notes: no quotes and no spaces around `=`; a `%` in a value is special to systemd, so use a hex secret. The PulseAudio cookie and D-Bus warnings in its log are harmless.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now dvd-pulse mediamtx dvd-service
sudo systemctl status dvd-pulse mediamtx dvd-service --no-pager
```

### 4.6 nginx and HTTPS

`/etc/nginx/sites-available/dvd`

```nginx
server {
    listen 80;
    server_name dvd.senseworldindustries.live;

    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location /ws/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_read_timeout 3600s;
    }
    location /whep/ {
        proxy_pass http://127.0.0.1:8889/;   # trailing slash strips /whep/
        proxy_set_header Host $host;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/dvd /etc/nginx/sites-enabled/dvd
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d dvd.senseworldindustries.live      # choose the HTTP→HTTPS redirect
```

Smoke test (a JSON "No such session" 404 means DNS, TLS, nginx and the Python service all work):

```bash
curl -i "https://dvd.senseworldindustries.live/api/session/x?key=y"
```

### 4.7 The ISO in S3

- Use the **region-specific** hostname. The service deliberately does not follow redirects.
- The object must be readable without credentials. The bucket here has ACLs enabled (`BucketOwnerPreferred`), so:
  ```bash
  aws s3 cp disc.iso s3://BUCKET/disc.iso --acl public-read --checksum-algorithm SHA256
  ```
- Verify from the VPS: `curl -I "https://BUCKET.s3.REGION.amazonaws.com/disc.iso"` must return `200` with the right `Content-Length`.
- Compare sizes: `aws s3api head-object --bucket BUCKET --key disc.iso --query ContentLength` against the local `ls -l`. A size of exactly **4294967295** means a truncated 32-bit copy (often a FAT32 drive).
- The cache name is derived from the **full URL**. If you replace the file under the same URL, delete the cached copy; or upload under a new key (`disc_v2.iso`) and update the shortcode.
- Confirm the image is a real DVD: `7z l disc.iso | grep -iE 'VIDEO_TS|\.IFO'` should list `VIDEO_TS.IFO` and `.VOB` files.

### 4.8 WordPress plugin

1. Zip the `dvd-iso-player` **folder** (the zip's top level must be that folder) and upload it via Plugins → Add New → Upload Plugin. Activate it.
2. Settings → **DVD ISO Player**:
   - Playback service URL: `https://dvd.senseworldindustries.live`
   - Shared secret: identical to `DVD_SECRET`
   - Optionally require login, and adjust the token lifetime.
3. Add the shortcode to a page:
   ```
   [dvd_player src="https://BUCKET.s3.REGION.amazonaws.com/disc.iso" title="My disc"]
   ```
   The `src` host must be in `DVD_ALLOWED_HOSTS`. The page HTML contains the URL, so treat it as public.

After changing the shortcode or plugin files, purge any page cache or minify cache (e.g. WP-Optimize) and hard-reload.

---

## 5. Configuration reference (`dvd-service.service` environment)

| Variable | Default | Meaning |
|---|---|---|
| `DVD_SECRET` | required | Shared HMAC secret (must match WordPress) |
| `DVD_ALLOWED_HOSTS` | empty (nothing allowed) | Comma-separated ISO hostnames the service may download from |
| `DVD_ALLOWED_ORIGINS` | empty | Comma-separated WordPress origins allowed by CORS |
| `DVD_CACHE_DIR` | `/var/cache/dvdplayer` | ISO cache |
| `DVD_MAX_SESSIONS` | `2` | Concurrent sessions (each is CPU-heavy) |
| `DVD_MAX_ISO_GB` | `9` | Maximum ISO size |
| `DVD_SESSION_MAX_MIN` | `180` | Hard session time limit |
| `DVD_RTSP_BASE` | `rtsp://127.0.0.1:8554` | Where ffmpeg publishes |
| `DVD_VLC` | `cvlc` | VLC binary |
| `DVD_VLC_VOUT` | `xcb_x11` | VLC video output (try `x11` or `xcb_xv` if it fails) |
| `DVD_FPS` | `25` | Capture frame rate |
| `DVD_X264_PRESET` | `ultrafast` | x264 preset |
| `DVD_BITRATE` | `2000k` | Video bitrate |
| `DVD_ASPECT` | empty | e.g. `16:9` stretches a 4:3 disc to fill the frame (distorts) |
| `DVD_HOVER` | off | Forward mouse-move events (extra CPU) |
| `DVD_DEBUG` | off | Show VLC/ffmpeg/Xvfb output in the journal |

After editing: `sudo systemctl daemon-reload && sudo systemctl restart dvd-service`.

### Controls

| Action | Keyboard | Sent to VLC as |
|---|---|---|
| Move in menu | Arrow keys | Up / Down / Left / Right |
| Select | Enter | Return |
| Disc menu / Back | M / Esc | `Shift+M` (both go to the root menu) |
| Pause | Space | space |
| Next / previous | PageDown / PageUp | `n` / `p` |
| Audio / subtitles | on-screen buttons | `b` / `v` |
| Fullscreen (browser) | F | n/a |

Clicking a menu button in the video also works, via `xdotool`.

---

## 6. Operations

```bash
sudo journalctl -fu dvd-service              # service log (add DVD_DEBUG=1 for VLC/ffmpeg output)
sudo journalctl -u mediamtx -n 30 --no-pager
ls -lh /var/cache/dvdplayer                  # cached ISOs, .part = download in progress
ps aux | grep -E 'Xvfb|vlc|ffmpeg|openbox' | grep -v grep
top -b -n1 | head -15                        # CPU: vlc + ffmpeg dominate
```

- **Stuck "busy":** `sudo systemctl restart dvd-service`; remove strays with `sudo pkill -9 -u dvd vlc` (run only when no session is active).
- **Rotate the secret:** change it in both WordPress and the unit file, then `daemon-reload` and restart.
- **Capacity:** budget roughly one CPU core per viewer. WordPress sharing the same VPS may slow down during playback.

---

## 7. Troubleshooting (problems met during setup)

| Symptom | Cause | Fix |
|---|---|---|
| `pip install` refused on Debian 12 | System Python is externally managed | Use the venv in 4.3 (`python3-venv` installed) |
| Service dies at start: `PermissionError … /var/cache/dvdplayer` | Cache folder missing or wrong owner | `mkdir`, `chown dvd:dvd` (4.2); `systemctl reset-failed` |
| Caddy: `listen tcp :80: address already in use` | nginx already owns 80/443 | Use nginx (4.6); disable Caddy |
| MediaMTX `status=203/EXEC` | Binary missing or not executable | `chmod 755`, `chown root:root` (4.4) |
| "Invalid or expired token" | Secret mismatch, or clock skew | Same hex secret in both places; check `timedatectl` |
| "Source host is not allowed" | Host not in `DVD_ALLOWED_HOSTS` | Exact hostname, no scheme or path |
| curl to S3: 403 | Object private, or wrong key | Check key with `aws s3 ls`; `put-object-acl --acl public-read` |
| S3 `301/307` | Wrong regional hostname | Use the object's region-specific URL |
| mpv: "DVD menu support has been removed" | Upstream removed it | Use VLC (this design) |
| "VLC did not start" / "video output creation failed" / "no vout window modules" | `vlc-plugin-video-output` missing | Install it (4.2) |
| WebRTC `deadline exceeded while waiting connection` | UDP/TCP 8189 blocked, or public IP not advertised | Open both in the provider firewall; set `webrtcAdditionalHosts`; test `timeout 5 bash -c '</dev/tcp/IP/8189'` from outside |
| Page says "busy" | Old sessions still alive | Restart `dvd-service`; use Eject or close the tab |
| Site loses styling | Unrelated cache/minify problem (404 on `wpo-minify` files) | Purge cache, fix cache folder permissions |

---

## 8. Known limitations

- **Unverified:** audio output, menu mouse-click alignment, and control latency after the latest tuning. Check these first on any new install.
- Back always returns to the **root menu**; VLC has no "previous menu" key.
- `--deinterlace=0` saves CPU but fast motion may show faint combing; remove it in `server.py` if that bothers you.
- A 4:3 disc is pillarboxed in the 16:9 stream unless `DVD_ASPECT=16:9` is set.
- Encrypted (CSS) discs are not supported; the player and ISO here are unencrypted and owned by the operator.
- Software H.264 encoding limits how many simultaneous viewers a small instance can serve.
- Anyone who learns a session id could request that stream from MediaMTX; ids are random but not otherwise authenticated.
