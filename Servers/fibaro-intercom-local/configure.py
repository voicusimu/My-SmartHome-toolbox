#!/usr/bin/env python3
"""Generate a private, site-specific runtime directory; never edit a live stack."""
import base64
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import quote

SOURCE = Path(__file__).resolve().parent
SOURCES = ("Dockerfile", "compose.yaml", "entrypoint.sh", ".dockerignore", ".gitignore",
           "hillhouse-audio-auto.py", "README.md")
LAN_NETWORKS = tuple(ipaddress.IPv4Network(x) for x in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def validate(pi, intercom, sip, camera, http_port, password, video_user, video_password):
    pi = ipaddress.IPv4Address(pi)
    intercom = ipaddress.IPv4Address(intercom)
    for addr in (pi, intercom):
        if not any(addr in net for net in LAN_NETWORKS):
            raise ValueError("Use private IPv4 LAN addresses (RFC 1918)")
    if pi == intercom:
        raise ValueError("RPi and intercom addresses must differ")
    if not re.fullmatch(r"FGIC-[A-Za-z0-9_-]{1,48}", sip):
        raise ValueError("Enter the FGIC SIP identity, e.g. FGIC-XXXXXXXX")
    if not camera or len(camera) > 80 or any(ord(c) < 32 or ord(c) == 127 for c in camera):
        raise ValueError("Camera name is empty, too long or contains control characters")
    http_port = int(http_port)
    if not 1024 <= http_port <= 65535 or http_port in (4447, 5079, 8500, 8561, 8562):
        raise ValueError("Camera FFmpeg HTTP port must be 1024-65535 and different from the bridge ports")
    # Baresip's account syntax quoted password. Fail closed on ambiguous escapes.
    if not password or any(c in '\"\\' or ord(c) < 32 or ord(c) == 127 for c in password):
        raise ValueError("Password empty or contains an unsupported quote, backslash or control character")
    if not video_user or ":" in video_user or len(video_user) > 512 or any(
            ord(c) < 32 or ord(c) == 127 for c in video_user):
        raise ValueError("Invalid Basic Auth username for local MJPEG")
    if not video_password or len(video_password) > 1024 or any(
            ord(c) < 32 or ord(c) == 127 for c in video_password):
        raise ValueError("Invalid password for local MJPEG")
    return str(pi), str(intercom), sip, camera, http_port


def write_private(path, data):
    # Exclusive creation; no accidental overwrite or symlink traversal after
    # newly creating a private destination directory.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(data)


def generate(dest, pi, intercom, sip, camera, http_port, password, video_user, video_password):
    pi, intercom, sip, camera, http_port = validate(
        pi, intercom, sip, camera, http_port, password, video_user, video_password)
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("Destination already exists; no files changed")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.mkdir(mode=0o700)
    for filename in SOURCES:
        shutil.copyfile(SOURCE / filename, dest / filename)
        (dest / filename).chmod(0o755 if filename == "entrypoint.sh" else 0o644)
    for subdir in ("cfg", "secrets"):
        (dest / subdir).mkdir(mode=0o700)
    write_private(dest / ".env", f"PI_IP={pi}\nINTERCOM_IP={intercom}\nINTERCOM_SIP_ID={sip}\n")
    template = (SOURCE / "baresip-config.template").read_text()
    write_private(dest / "cfg/config", template.replace("@PI_IP@", pi))
    write_private(dest / "cfg/accounts",
                  f"<sip:hillhouse@{pi}:5079;transport=tcp>;regint=0;mediaenc=srtp-mand;"
                  "audio_codecs=PCMU/8000/1,PCMA/8000/1\n")
    write_private(dest / "secrets/fibaro-account",
                  '<sip:fibaro@sip.cloud.fibaro.com;transport=tcp>;auth_user=fibaro;'
                  f'auth_pass="{password}";outbound="sip:{intercom}:5060;transport=tcp";'
                  'regint=180;answermode=manual;mediaenc=srtp-mand;'
                  'audio_codecs=PCMU/8000/1,PCMA/8000/1\n')
    # Nginx receives a private complete server config at runtime.
    # This Base64 credential is reversible and must be treated as a password.
    basic = base64.b64encode(f"{video_user}:{video_password}".encode("utf-8")).decode("ascii")
    nginx = (SOURCE / "nginx-mjpeg.template").read_text()
    write_private(dest / "secrets/mjpeg-nginx.conf",
                  nginx.replace("@INTERCOM_IP@", intercom).replace("@BASIC_AUTH@", basic))
    # A complete camera object, but not a whole Homebridge platform config.
    # Homebridge runs on this host and uses the loopback-only reverse proxy.
    audio = {
        "name": camera,
        "doorbell": True,
        "videoConfig": {
            "source": "-i http://127.0.0.1:8500 -f s16le -ar 8000 -ac 1 -i tcp://127.0.0.1:8561",
            "stillImageSource": "-i http://127.0.0.1:8500",
            "mapvideo": "0:v:0",
            "audio": True,
            "mapaudio": "1:a:0",
            "returnAudioTarget": "-acodec pcm_s16le -ar 8000 -ac 1 -f s16le tcp://127.0.0.1:8562",
            "forceMax": False,
            "vcodec": "libx264",
            "acodec": "libfdk_aac",
            "recording": False,
            "prebuffer": False,
        }
    }
    write_private(dest / "homebridge-camera-audio.json", json.dumps(audio, indent=2) + "\n")
    endpoint = f"http://{pi}:{http_port}/doorbell?{quote(camera, safe='')}"
    qa = '''-- Reference HC3 QuickApp for a binary sensor. Adapt the existing scene
-- to call triggerBell when the physical button is pressed.
function QuickApp:onInit()
    self:updateProperty("value", false)
    self.http = net.HTTPClient()
end

function QuickApp:triggerBell()
    self:updateProperty("value", true)
    self.http:request("ENDPOINT", {
        options = {method = "GET", timeout = 3000},
        success = function(response)
            self:debug("Camera Doorbell HTTP: " .. response.status)
        end,
        error = function(err)
            self:error("Camera Doorbell: " .. tostring(err))
        end
    })
    hub.setTimeout(3000, function()
        self:updateProperty("value", false)
    end)
end
'''
    write_private(dest / "hc3-doorbell.lua", qa.replace("ENDPOINT", endpoint))
    write_private(dest / "camera-setup.txt",
                  f"Camera name: {camera}\n"
                  f"Camera FFmpeg HTTP port: {http_port}\n"
                  "Set porthttp on the Camera FFmpeg platform (not the camera object).\n"
                  "The local Nginx proxy is listening at http://127.0.0.1:8500, "
                  "accessible only on this host. It authenticates to the intercom locally.\n"
                  "Merge the generated camera object into your existing Camera FFmpeg config.\n"
                  "Keep any existing child bridge identity, accessories and unrelated settings.\n"
                  "The stillImageSource is video-only; keep recording/prebuffer disabled "
                  "until live calls and doorbell acceptance are confirmed.\n"
                  f"HC3 doorbell endpoint: {endpoint}\n")


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: configure.py DESTINATION")
    if not sys.stdin.isatty():
        raise SystemExit("Run interactively on the Pi; do not pipe a password or put it on the command line")
    dest = Path(sys.argv[1]).expanduser().absolute()
    if dest.exists() or dest.is_symlink():
        raise SystemExit("Destination already exists; nothing modified. Choose a new directory.")
    print("Configure the local Fibaro FGIC-002 audio and video bridge.")
    pi = input("RPi IPv4 LAN address: ").strip()
    intercom = input("Intercom IPv4 LAN address: ").strip()
    sip = input("Intercom SIP identity (FGIC-...): ").strip()
    camera = input("Camera FFmpeg camera name [Intercom]: ").strip() or "Intercom"
    port = input("Camera FFmpeg HTTP port [8558]: ").strip() or "8558"
    password = getpass.getpass("Registered Fibaro SIP account password (not the cloud login): ")
    video_user = getpass.getpass("Intercom local HTTP/MJPEG username (Fibaro email address): ")
    video_password = getpass.getpass("Intercom local HTTP/MJPEG password: ")
    try:
        generate(dest, pi, intercom, sip, camera, port, password, video_user, video_password)
    except (ValueError, OSError) as exc:
        # Never echo credential values. OSError may include paths, not contents.
        raise SystemExit(f"Configuration failed: {exc}")
    print(f"Generated private configuration at {dest}")


if __name__ == "__main__":
    main()
