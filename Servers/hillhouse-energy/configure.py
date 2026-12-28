#!/usr/bin/env python3
"""Offline wizard: stage fresh config, source and systemd templates."""
import argparse, datetime as dt, getpass, ipaddress, json, os, re, secrets, shutil, socket, sys
from pathlib import Path
from zoneinfo import ZoneInfo
import pwd

SOURCE=Path(__file__).resolve().parent
def name(v):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}",v):raise ValueError("use 1–48 letters, digits, underscore or hyphen")
    return v
def ip(v):
    a=ipaddress.IPv4Address(v)
    # RFC1918 unicast host IP only, no WAN or loopback binding.
    if not any(a in ipaddress.IPv4Network(n) for n in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16")):
        raise ValueError("choose a private Pi/HC3 LAN IPv4 address")
    return str(a)
def port(v):
    n=int(v)
    if not 1024<=n<=65535:raise ValueError("port must be 1024–65535")
    return n
def zone(v): ZoneInfo(v);return v
def factor(v):
    n=int(v)
    if n not in (1,10):raise ValueError("enter 1 or 10")
    return n
def year(v):
    n=int(v)
    if not 2000<=n<=2100:raise ValueError("enter 2000–2100")
    return n
def display(v):
    if not v or len(v)>96 or any(ord(x)<32 for x in v):raise ValueError("use a 1–96 character label")
    return v
def image(v):
    # explicit tag or digest required; no shell/Compose interpolation characters.
    if len(v)>200 or not re.fullmatch(r"[a-z0-9._/-]+(?::[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})",v):
        raise ValueError("enter an explicit Docker repository:tag or repository@sha256:digest")
    return v
def ask(label,default,validate=str):
    while True:
        val=input(f"{label} [{default}]: ").strip() or str(default)
        try:return validate(val)
        except (ValueError,TypeError) as e:print("Invalid:",e,file=sys.stderr)
def password(label):
    while True:
        a=getpass.getpass(label+" (empty = generate strong password): ")
        if not a:return secrets.token_urlsafe(27)
        if len(a)<16 or a!=a.strip() or "\n" in a or "\r" in a:
            print("Use at least 16 characters, no surrounding whitespace.",file=sys.stderr);continue
        if a!=getpass.getpass("Repeat password: "):
            print("Passwords differ.",file=sys.stderr);continue
        return a
def write(dest,text,mode=0o600):
    dest.parent.mkdir(parents=True,exist_ok=True)
    with dest.open("x",encoding="utf-8") as f:f.write(text)
    dest.chmod(mode)
def create(dest,cfg,creds,images,owner=None):
    dest=Path(dest).absolute()
    if not re.fullmatch(r"/[A-Za-z0-9._/-]+",str(dest)):
        raise ValueError("installation path may not contain whitespace or special characters")
    if dest.exists() or dest.is_symlink():raise ValueError("destination exists; refusing to overwrite")
    if any(p.is_symlink() for p in dest.parents):raise ValueError("symlinked parent directory not allowed")
    owner=owner or pwd.getpwuid(os.getuid()).pw_name
    if not re.fullmatch(r"[a-zA-Z0-9_-]+",owner):raise ValueError("unsupported Linux username")
    for k in ("pi_ip","hc3_ip"):
        if cfg[k]:ip(cfg[k])
    if cfg["hc3_ip"] and cfg["hc3_ip"]==cfg["pi_ip"]:raise ValueError("HC3 and Pi addresses must differ")
    if len({cfg[k] for k in ("influx_port","grafana_port","web_port","watch_port")})!=4:raise ValueError("ports must be distinct")
    from runtime.runtime_config import load
    dest.mkdir(mode=0o700,parents=True,exist_ok=False)
    for f in ("hh5_peaks.py","hh5_kwh.py","runtime_config.py","compose.yaml","bootstrap_db.py","watch.py"):
        shutil.copyfile(SOURCE/"runtime"/f,dest/f);(dest/f).chmod(0o600)
    (dest/"energy-web").mkdir()
    for f in ("server.py","index.html"):
        shutil.copyfile(SOURCE/"runtime"/"energy-web"/f,dest/"energy-web"/f);(dest/"energy-web"/f).chmod(0o600)
    write(dest/"settings.json",json.dumps(cfg,indent=2,ensure_ascii=False)+"\n")
    load(dest/"settings.json")
    env=dict(PI_IP=cfg["pi_ip"],TZ=cfg["timezone"],INFLUX_ORG=cfg["influx_org"],
             INFLUX_PORT=cfg["influx_port"],GRAFANA_PORT=cfg["grafana_port"],WEB_PORT=cfg["web_port"],
             GRAFANA_USER=cfg["grafana_user"],APP_UID=os.getuid(),APP_GID=os.getgid(),
             INFLUX_IMAGE=images["influx"],GRAFANA_IMAGE=images["grafana"],WEB_IMAGE=images["web"])
    write(dest/".env","".join(f"{k}={v}\n" for k,v in env.items()))
    for k,v in creds.items():write(dest/"secrets"/k,v+"\n")
    for name in ("history-import.py","collector-deye-hv.py","install-collector.sh"):
        if (SOURCE/name).is_file():
            shutil.copyfile(SOURCE/name,dest/name)
            (dest/name).chmod(0o700 if name.endswith(".sh") else 0o600)
    write(dest/"units"/"hillhouse-5m.service",f"""[Unit]
Description=Hillhouse local 5-minute peaks and energy
After=docker.service
Requires=docker.service
[Service]
Type=oneshot
User={owner}
WorkingDirectory={dest}
ExecStart=/usr/bin/python3 -B hh5_peaks.py sync
ExecStart=/usr/bin/python3 -B hh5_kwh.py
TimeoutStartSec=2h
NoNewPrivileges=yes
PrivateTmp=yes
UMask=0077
""")
    write(dest/"units"/"hillhouse-5m.timer","""[Unit]
Description=Hillhouse 5-minute archive
[Timer]
OnCalendar=*-*-* *:02,07,12,17,22,27,32,37,42,47,52,57:00
Persistent=true
AccuracySec=5s
[Install]
WantedBy=timers.target
""")
    if cfg["hc3_ip"]:
        write(dest/"units"/"hh-watch.service",f"""[Unit]
Description=Hillhouse local energy health endpoint for HC3
After=network-online.target docker.service
[Service]
User={owner}
WorkingDirectory={dest}
ExecStart=/usr/bin/python3 -B {dest}/watch.py
Restart=on-failure
RestartSec=15
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
UMask=0077
[Install]
WantedBy=multi-user.target
""")
    write(dest/"collector-setup.txt",f"""Install/parameterize a compatible local Deye HC3 QA separately (not a Pi-side Deye collector).
Influx endpoint: http://{cfg['pi_ip']}:{cfg['influx_port']}
Organization: {cfg['influx_org']}
Bucket: energy
location tag: {cfg['location']}
inverter tag: {cfg['inverter']}
Raw writer token: read privately from {dest}/secrets/collector_token after database setup.
Do not use the admin or historian token in HC3.
Expected line protocol fields (same timestamp):
  deye_grid: ct_total, internal_total (W, grid import positive/export negative)
  deye_load: power_total (W)
  deye_battery: power (W, discharge positive), soc (%)
  deye_pv_raw: power_1 through power_4 (four fields, configured raw PV scale ×{cfg['pv_factor']})
Do not assume register numbers or multipliers match other Deye models. Use a
compatible read-only collector and verify actual samples before judging charts.
Grafana: http://{cfg['pi_ip']}:{cfg['grafana_port']}
Hillhouse Energy: http://{cfg['pi_ip']}:{cfg['web_port']}/hh/
Health endpoint (if enabled): http://{cfg['pi_ip']}:{cfg['watch_port']}/health (only configured HC3 IP)
Local passwords: secrets/influx_password, secrets/grafana_password, secrets/web_password.
No Internet forwarding. Plain LAN HTTP; use trusted private network/VPN or your own HTTPS proxy.
""")
    write(dest/".gitignore",".env\nsecrets/\nsettings.json\ngrafana/\ncollector-setup.txt\ncollector.json\n.collector-venv/\n.history-import.lock\nhistory-exports/\nprivate-export*/\n.hillhouse5-*\n__pycache__/\n")
    return dest
def wizard(dest):
    if os.getuid()==0:raise SystemExit("Run wizard as the normal RPi owner, not sudo.")
    print("New standalone Hillhouse Energy installation. Existing stacks/data are never adopted or overwritten.")
    cfg={}
    cfg["pi_ip"]=ask("Static/reserved Pi LAN IPv4 (no default)", "",ip)
    cfg["influx_port"]=ask("InfluxDB port",8086,port)
    cfg["grafana_port"]=ask("Grafana port",3000,port)
    cfg["web_port"]=ask("Energy Web port",8787,port)
    cfg["watch_port"]=ask("Optional HC3 health port",8791,port)
    hc=input("HC3 LAN IPv4 for restricted health endpoint (empty=disabled): ").strip()
    cfg["hc3_ip"]=ip(hc) if hc else ""
    cfg["timezone"]=ask("IANA time zone","UTC",zone)
    cfg["influx_org"]=ask("Influx organization","Hillhouse",name)
    cfg["location"]=ask("Location tag (must match collector)","local",name)
    cfg["inverter"]=ask("Inverter tag (must match collector)","deye",name)
    cfg["pv_factor"]=ask("Raw PV multiplier; choose 1 for already-correct W, 10 only if confirmed",1,factor)
    today=dt.datetime.now(ZoneInfo(cfg["timezone"])).date()
    def cutover(v):
        x=dt.date.fromisoformat(v)
        if x>today:raise ValueError("cutover cannot be in future")
        return str(x)
    cfg["history_cutover_date"]=ask("First day of LOCAL data (history imports end before this day)",today,cutover)
    cfg["history_start_year"]=ask("Earliest history year",2020,year)
    cfg["site_title"]=ask("Energy dashboard title","Hillhouse",display)
    cfg["site_subtitle"]=ask("Energy dashboard subtitle","Local solar system",display)
    cfg["battery_label"]=ask("Battery model/capacity label","Battery",display)
    cfg["extra_load_label"]=ask("Estimated non-LOAD label","Non-LOAD est.",display)
    cfg["web_username"]=ask("Energy Web username","hillhouse",name)
    cfg["grafana_user"]=ask("Grafana administrator username","admin",name)
    cfg["influx_url"]=f"http://127.0.0.1:{cfg['influx_port']}"
    images={"influx":ask("InfluxDB image (2.x with Flux)","influxdb:2",image),
            "grafana":ask("Grafana image (Flux data source)","grafana/grafana:latest",image),
            "web":ask("Python web image","python:3.12-slim-bookworm",image)}
    print("Production originally used these image tags; choose a verified pinned release/digest for reproducible installs.")
    creds={"influx_username":ask("InfluxDB setup username","admin",name),
           "influx_password":password("InfluxDB setup password"),
           "grafana_password":password("Grafana password"),
           "web_password":password("Energy Web password"),
           "influx_token":secrets.token_urlsafe(48)}
    try:out=create(dest,cfg,creds,images)
    except ValueError as e:raise SystemExit(str(e))
    print("Private staged installation:",out)
    print("Passwords generated or entered are in its secrets/ folder; never attach or commit that folder.")
if __name__=="__main__":
    os.umask(0o077)
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("destination")
    wizard(ap.parse_args().destination)
