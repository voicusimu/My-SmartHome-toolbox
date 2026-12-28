"""Non-secret installer-selected energy settings."""
import datetime as dt
import ipaddress
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit, quote
CONFIG = Path(__file__).with_name("settings.json")
def load(path=CONFIG):
    d=json.loads(Path(path).read_text())
    for name in ("influx_org","location","inverter","web_username"):
        if not isinstance(d[name],str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}",d[name]):
            raise ValueError(f"Invalid {name}: choose 1-48 letters/digits/_/-")
    ZoneInfo(d["timezone"])
    if d["pv_factor"] not in (1,10):raise ValueError("PV factor must be 1 or 10")
    u=urlsplit(d["influx_url"])
    if u.scheme!="http" or u.hostname!="127.0.0.1" or not u.port or u.path or u.query or u.fragment or u.username:
        raise ValueError("Host InfluxDB URL must be a loopback HTTP address and port")
    start=d["history_start_year"]
    if not isinstance(start,int) or not 2000<=start<=2100:raise ValueError("Invalid history start year")
    cut=dt.date.fromisoformat(d["history_cutover_date"])
    if cut.year<start:raise ValueError("Cutover precedes history start")
    ipaddress.IPv4Address(d["pi_ip"])
    hc3=d.get("hc3_ip")
    if hc3:ipaddress.IPv4Address(hc3)
    for k in ("influx_port","grafana_port","web_port","watch_port"):
        if not isinstance(d[k],int) or not 1024<=d[k]<=65535:raise ValueError(f"Invalid {k}")
    return d
def org_query(d):return quote(d["influx_org"],safe="")
