"""Private LAN energy health endpoint; only selected HC3 has access."""
import json,shutil,subprocess as sp,time
from pathlib import Path as P
from http.server import BaseHTTPRequestHandler,HTTPServer
from urllib.request import build_opener,ProxyHandler
from datetime import datetime
from zoneinfo import ZoneInfo
from runtime_config import load
CFG=load()
BASE=P(__file__).parent
BACKUP=P("/var/lib/hillhouse-energy-backup/status.json")
BACKUP_MARK=P("/var/lib/hillhouse-energy-backup/last-ok")
def active(unit,state="is-active"):
    try:return sp.run(["systemctl",state,"--quiet",unit],timeout=3).returncode==0
    except (OSError,sp.SubprocessError):return False
def board():
    issues=[]
    def clock(t):return datetime.fromtimestamp(t,ZoneInfo(CFG["timezone"])).strftime("%d.%m %H:%M")
    try:
        last=min(int((BASE/(".hillhouse5-"+x+"-next")).read_text()) for x in ("peaks","kwh"))
        archive=clock(last)
        if time.time()-last>900:issues.append("Archive delayed")
    except (ValueError,OSError):archive="?";issues.append("Waiting for first archive interval / collector")
    if not active("hillhouse-5m.timer"):issues.append("Archive timer inactive")
    try:
        backup_configured=BACKUP.exists() or active("hillhouse-energy-backup.timer")
        backup=clock(BACKUP_MARK.stat().st_mtime) if BACKUP_MARK.is_file() else "?"
        if backup_configured and (not active("hillhouse-energy-backup.timer") or active("hillhouse-energy-backup.service","is-failed")):
            issues.append("Backup timer inactive or service failed")
        if backup_configured and (not BACKUP_MARK.exists() or time.time()-BACKUP_MARK.stat().st_mtime>30*3600):
            issues.append("Backup not confirmed in last 30 h")
    except OSError:backup_configured=False;backup="?"
    def probe(name,port,path):
        try:
            with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}{path}",timeout=2) as res:
                if name=="Grafana":ok=json.load(res).get("database")=="ok"
                elif name=="InfluxDB":ok=json.load(res).get("status")=="pass"
                else:ok=res.status==200
        except Exception:ok=False
        if not ok:issues.append(name+" unavailable")
        return ok
    probes={n:probe(n,p,path) for n,p,path in (("Grafana",CFG["grafana_port"],"/api/health"),
        ("InfluxDB",CFG["influx_port"],"/health"),("Energy",CFG["web_port"],"/hh/"))}
    def read_temp():
        try:return "%.1f °C"%(float(P("/sys/class/thermal/thermal_zone0/temp").read_text())/1000)
        except Exception:return "—"
    def cpu():
        v=list(map(int,P("/proc/stat").read_text().splitlines()[0].split()[1:9]))
        return sum(v),v[3]+v[4]
    try:a,b=cpu();time.sleep(.4);c,d=cpu();load_pct="%.0f%%"%(100*(1-(d-b)/(c-a)))
    except Exception:load_pct="—"
    try:
        mem={x.split(":")[0]:int(x.split()[1]) for x in P("/proc/meminfo").read_text().splitlines() if x.startswith(("MemAvailable:","MemTotal:"))}
        ram="%.0f%%"%(100*(1-mem["MemAvailable"]/mem["MemTotal"]))
    except Exception:ram="—"
    try:
        mins=int(float(P("/proc/uptime").read_text().split()[0])//60)
        age="%dd %02dh %02dm"%(mins//1440,mins//60%24,mins%60)
    except Exception:age="—"
    free=shutil.disk_usage(BASE).free
    if free<3*2**30:issues.append("Storage below 3 GiB free")
    temp=read_temp()
    disk="%.1f GiB"%(free/2**30)
    def led(ok):return "🟢 " if ok else "🔴 "
    cols=["CPU "+load_pct,"RAM "+ram,"CPU "+temp,"Uptime "+age,"Free "+disk,
          "Backup media monitored" if backup_configured else "Backup not configured",
          "Homebridge not monitored","WireGuard not monitored"]
    cols.extend(led(ok)+n for n,ok in probes.items())
    cols.extend(["Archive · 5 min","Until",archive,"Last backup",backup if backup_configured else "not configured"])
    return dict(cols=cols,updated=clock(time.time()),issues=issues,stamp=int(time.time()),lines=[
        "RPi · "+temp+" · "+age,"CPU "+load_pct+" / RAM "+ram+" / Free "+disk,
        "Archive · "+archive,"Backup · "+backup if backup_configured else "Backup not configured",
        " ".join(led(ok)+n for n,ok in probes.items())])
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def do_GET(self):
        if self.client_address[0]!=CFG["hc3_ip"] or self.path!="/health":
            self.send_error(403);return
        try:data=json.dumps(board()).encode()
        except Exception:self.send_error(503);return
        self.send_response(200);self.send_header("Content-Type","application/json")
        self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(data)))
        self.end_headers();self.wfile.write(data)
class Server(HTTPServer):
    def get_request(self):
        s,a=super().get_request();s.settimeout(4);return s,a
    def verify_request(self,s,a):return a[0]==CFG["hc3_ip"]
if __name__=="__main__":
    if not CFG["hc3_ip"]:raise SystemExit("HC3 health endpoint not configured")
    Server((CFG["pi_ip"],CFG["watch_port"]),Handler).serve_forever()
