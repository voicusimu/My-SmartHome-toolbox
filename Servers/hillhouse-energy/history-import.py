#!/usr/bin/env python3
"""Optional EU Deye OpenAPI history download and local, non-overwriting import.

No cloud credentials are stored. Download and import are deliberately separate.
Only history before the configured local-data cutover is eligible.
"""
import argparse, csv, datetime as dt, fcntl, getpass, hashlib, ipaddress, json
import math, os, re, sys, time
from pathlib import Path
from urllib import error, parse, request
from zoneinfo import ZoneInfo

CLOUD = "https://eu1-developer.deyecloud.com/v1.0/"
DAY = dt.timedelta(days=1)
BUCKET = "energy_history"
DAILY = dict(zip("generationValue consumptionValue purchaseValue gridValue chargeValue dischargeValue".split(),
                 "pv consum import export incarcare descarcare".split()))
PROFILE = dict(zip("generationPower consumptionPower batteryPower batterySOC".split(),"pv consum bat soc".split()))
MEASUREMENTS = {"daily": set(DAILY.values()), "profile": set(PROFILE.values()) | {"grid"}}

class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None
OPENER = request.build_opener(request.ProxyHandler({}), NoRedirect)
def need(condition, message):
    if not condition: raise ValueError(message)
def local_day(s): return dt.date.fromisoformat(s)
def days(a,b):
    while a <= b: yield a; a += DAY
def months(a,b):
    while a <= b:
        end=min(b,(a.replace(day=1)+dt.timedelta(days=32)).replace(day=1)-DAY)
        yield a,end
        a=end+DAY
def midnight(d,tz): return int(dt.datetime.combine(d,dt.time(),tz).timestamp())
def numeric(x):
    if x is None or x=="": return None
    if isinstance(x,bool):raise ValueError("Unexpected boolean numeric value")
    v=float(x)
    need(math.isfinite(v),"Nonfinite history value")
    return v
def epoch(row,tz):
    raw=row.get("timeStamp")
    if raw is None:return None
    try:
        v=numeric(raw)
    except (ValueError,TypeError):
        t=dt.datetime.fromisoformat(str(raw).replace("Z","+00:00"))
        need(t.tzinfo is not None,"Profile timestamp must include timezone or Unix epoch")
        return int(t.timestamp())
    if v is None:return None
    if v>1e11:v/=1000
    need(v==int(v),"Subsecond data is not aligned to the expected history grid")
    return int(v)
def daily_date(row,tz):
    if all(k in row for k in ("year","month","day")):
        return dt.date(*(int(row[k]) for k in ("year","month","day")))
    if "timeStamp" in row:
        s=str(row["timeStamp"])
        if re.fullmatch(r"\d{8}",s):return dt.datetime.strptime(s,"%Y%m%d").date()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}",s):return local_day(s)
        t=epoch(row,tz)
        if t is not None:return dt.datetime.fromtimestamp(t,tz).date()
    raise ValueError("Daily history response lacks an interpretable date")
def settings(path):
    q=json.loads((path/"settings.json").read_text())
    for k in ("timezone","influx_org","location","history_cutover_date","influx_url"):
        need(isinstance(q.get(k),str) and q[k],f"Missing settings.json key: {k}")
    need(re.fullmatch(r"[A-Za-z0-9_-]+",q["location"]),"Invalid location tag")
    URL=parse.urlsplit(q["influx_url"])
    need(URL.scheme in ("http","https") and URL.hostname and not URL.username and not URL.password and not URL.query and not URL.fragment and URL.path in ("","/"),"Invalid Influx URL")
    if URL.scheme=="http":
        try:loopback=ipaddress.ip_address(URL.hostname).is_loopback
        except ValueError:loopback=URL.hostname=="localhost"
        need(loopback,"Use HTTPS for non-loopback InfluxDB connections")
    q["tz"]=ZoneInfo(q["timezone"]);q["cutover"]=local_day(q["history_cutover_date"])
    return q
def private_write(path, data):
    if path.exists() or path.is_symlink(): raise ValueError(f"Refusing overwrite: {path.name}")
    from tempfile import NamedTemporaryFile
    temp=None
    try:
        with NamedTemporaryFile(mode="w",encoding="utf-8",dir=path.parent,delete=False) as f:
            temp=Path(f.name);json.dump(data,f,ensure_ascii=False,allow_nan=False);f.flush();os.fsync(f.fileno())
        temp.chmod(0o600);os.link(temp,path)
    finally:
        if temp is not None:temp.unlink(missing_ok=True)
def private_load(path):
    need(path.is_file() and not path.is_symlink(),f"Missing or unsafe file: {path.name}")
    return json.loads(path.read_text())
def cloud_post(endpoint, body, token=None):
    need(endpoint.split("?")[0] in ("account/token","station/list","station/history"),"Disallowed cloud operation")
    headers={"Content-Type":"application/json","Accept":"application/json"}
    if token:headers["Authorization"]="Bearer "+token
    time.sleep(3)
    req=request.Request(CLOUD+endpoint,json.dumps(body).encode(),headers,method="POST")
    try:
        with OPENER.open(req,timeout=45) as response:
            obj=json.load(response)
    except error.HTTPError as e:raise ValueError(f"Deye API HTTP {e.code}; inspect API permissions and usage limits. No automatic retry.") from None
    except (OSError,ValueError):raise ValueError("Deye API transport or malformed response") from None
    need(isinstance(obj,dict) and obj.get("success") is not False,"Deye API rejected the request")
    return obj["data"] if isinstance(obj.get("data"),dict) else obj
def date_range(a,b,q):
    need(a<=b<q["cutover"],f"History must end before {q['cutover']}; local data has priority")
def download(q,out,start,end):
    date_range(start,end,q)
    need(not out.is_symlink() and not any(x.is_symlink() for x in out.absolute().parents),"Unsafe export path")
    existing_manifest=private_load(out/"manifest.json") if out.is_dir() else None
    need(not out.exists() or existing_manifest is not None,"Choose a new private export directory")
    if existing_manifest:
        need(existing_manifest.get("timezone")==q["timezone"] and existing_manifest.get("start")==str(start) and existing_manifest.get("end")==str(end),"Existing export range/timezone differs")
    print(f"EU Deye OpenAPI; at most {(end-start).days+1+len(list(months(start,end)))+2} requests, spaced at least 3 seconds. Existing complete files will be reused.")
    need(input("Download historical data (read only)? Type DOWNLOAD: ")=="DOWNLOAD","Cancelled")
    app=getpass.getpass("Deye developer App ID: ").strip()
    secret=getpass.getpass("Deye developer App Secret: ").strip()
    email=getpass.getpass("Deye Cloud email: ").strip()
    password=getpass.getpass("Deye Cloud password: ")
    need(all((app,secret,email,password)),"Credentials required")
    auth=cloud_post("account/token?"+parse.urlencode({"appId":app}),
       {"appSecret":secret,"email":email,"password":hashlib.sha256(password.encode()).hexdigest()})
    del password,secret,email,app
    token=auth.get("accessToken");del auth
    need(isinstance(token,str) and token,"Access token missing")
    sites=cloud_post("station/list",{"page":1,"size":200},token).get("stationList")
    need(isinstance(sites,list) and sites,"No stations visible")
    for i,site in enumerate(sites,1):
        need(isinstance(site,dict),"Malformed station list")
        name=site.get("name") or site.get("stationName") or "Unnamed"
        name="".join(c for c in str(name) if c.isprintable())[:100]
        print(f"{i}. {name}")
    idx=int(input("Station number: "));need(1<=idx<=len(sites),"Invalid station")
    site=sites[idx-1];sid=int(site.get("id") or site["stationId"]);need(sid>0,"Invalid station ID")
    if existing_manifest:
        need(existing_manifest.get("version")==1 and existing_manifest.get("station_id")==sid,"Existing export belongs to a different station/version")
    else:
        out.mkdir(mode=0o700,parents=True,exist_ok=False)
        private_write(out/"manifest.json",{"version":1,"station_id":sid,"timezone":q["timezone"],"start":str(start),"end":str(end)})
    def chunk(granularity,a,b):
        dest=out/f"{granularity}_{a}_{b}.json"
        if dest.exists():
            need(isinstance(private_load(dest),list),"Existing export file malformed; review before resuming")
            return
        obj=cloud_post("station/history",{"stationId":sid,"granularity":granularity,"startAt":str(a),"endAt":str(b)},token)
        rows=obj.get("stationDataItems")
        need(isinstance(rows,list),"Unexpected station history response")
        private_write(dest,rows)
    for a,b in months(start,end):
        chunk(2,a,b)
        for day in days(a,b):chunk(1,day,day)
        print(f"Downloaded through {b}",flush=True)
    print("Private export complete. No InfluxDB data changed.")

def prepare(q,src,battery_start=None):
    meta=private_load(src/"manifest.json")
    need(meta.get("version")==1 and meta.get("timezone")==q["timezone"],"Export timezone/version mismatch")
    start,end=map(local_day,(meta["start"],meta["end"]));date_range(start,end,q)
    need(isinstance(meta.get("station_id"),int) and meta["station_id"]>0,"Invalid station identity")
    points={};stats={"missing_daily":0,"missing_profile_files":0,"off_grid":0,"out_of_range":0}
    def add(m,t,values):
        if not values:return
        key=(m,t)
        if key in points:need(points[key]==values,"Conflicting duplicate timestamp; not importing")
        points[key]=values
    counts=set()
    for a,b in months(start,end):
        f=src/f"2_{a}_{b}.json"
        rows=private_load(f);need(isinstance(rows,list),"Malformed daily record file")
        for r in rows:
            d=daily_date(r,q["tz"])
            if not a<=d<=b:stats["out_of_range"]+=1;continue
            vals={v:numeric(r.get(k)) for k,v in DAILY.items()}
            if battery_start and d<battery_start:
                for k in ("incarcare","descarcare"):
                    if vals[k] is None:vals[k]=0
            if any(v is None or v<0 for v in vals.values()):continue
            add("daily",midnight(d,q["tz"]),vals);counts.add(d)
        for d in days(a,b):
            f=src/f"1_{d}_{d}.json"
            if not f.exists():stats["missing_profile_files"]+=1;continue
            rows=private_load(f);need(isinstance(rows,list),"Malformed profile file")
            for r in rows:
                t=epoch(r,q["tz"])
                if t is None or not midnight(d,q["tz"])<=t<midnight(d+DAY,q["tz"]):
                    stats["out_of_range"]+=1;continue
                if t%300:stats["off_grid"]+=1;continue
                v={name:numeric(r.get(api)) for api,name in PROFILE.items()}
                g=numeric(r.get("wirePower"))
                if g is None:
                    # When both directional powers are present, compute signed net.
                    # If a single direction is missing, do not fabricate net power.
                    imp,exp=numeric(r.get("purchasePower")),numeric(r.get("gridPower"))
                    if imp is not None and exp is not None and imp>=0 and exp>=0:g=imp-exp
                v["grid"]=g
                if battery_start and d<battery_start:v["bat"]=v["soc"]=None
                if v["soc"] is not None and not 0<=v["soc"]<=100:v["soc"]=None
                if v["pv"] is not None and v["pv"]<0:v["pv"]=None
                if v["consum"] is not None and v["consum"]<0:v["consum"]=None
                v={k:(x if k=="soc" else x/1000) for k,x in v.items() if x is not None}
                add("profile",t,v)
    stats["missing_daily"]=(end-start).days+1-len(counts)
    need(points,"No valid points found")
    return start,end,points,stats
def lp(q,m,t,fields):
    need(m in MEASUREMENTS and set(fields)<=MEASUREMENTS[m],"Unknown history measurement or field")
    return f"{m},location={q['location']} "+",".join(f"{k}={float(v)}" for k,v in sorted(fields.items()))+f" {t}"
def influx_post(q,endpoint,token,data,typ,accept):
    url=q["influx_url"].rstrip("/")+"/api/v2/"+endpoint
    req=request.Request(url,data=data.encode(),headers={"Content-Type":typ,"Accept":accept,"Authorization":"Token "+token},method="POST")
    try:return OPENER.open(req,timeout=180)
    except error.HTTPError as e:raise ValueError(f"InfluxDB HTTP {e.code}; history import halted") from None
    except OSError:raise ValueError("InfluxDB transport error; write outcome may be uncertain. Rerun plan/apply to reconcile identical points.") from None
def existing(q,token,a,b):
    flux=f'from(bucket:"{BUCKET}") |> range(start:{midnight(a,q["tz"])}, stop:{midnight(b+DAY,q["tz"])}) |> filter(fn:(r)=>r.location=="{q["location"]}" and (r._measurement=="daily" or r._measurement=="profile"))'
    endpoint="query?"+parse.urlencode({"org":q["influx_org"]})
    data={}
    with influx_post(q,endpoint,token,flux,"application/vnd.flux","application/csv") as response:
        header=None
        for line in csv.reader(x.decode() for x in response):
            if not line or line[0].startswith("#"):continue
            if "error" in line:raise ValueError("Existing history query failed")
            if "_field" in line and "_time" in line:header=line;continue
            need(header is not None,"Unexpected history query CSV")
            r=dict(zip(header,line))
            other=set(k for k,v in r.items() if v)-{"","result","table","_start","_stop","_time","_value","_field","_measurement","location"}
            need(not other,"Existing history has unexpected tags; refusing possible duplicate series")
            if r.get("_value") in ("",None):continue
            t=int(dt.datetime.fromisoformat(r["_time"].replace("Z","+00:00")).timestamp())
            key=(r["_measurement"],t,r["_field"]);val=numeric(r["_value"])
            need(key not in data or data[key]==val,"Conflicting existing history")
            data[key]=val
    return data
def preflight(q,token,points,a,b):
    batches=[]
    for lo,hi in months(a,b):
        start,stop=midnight(lo,q["tz"]),midnight(hi+DAY,q["tz"])
        current={(m,t):v for (m,t),v in points.items() if start<=t<stop}
        rows=existing(q,token,lo,hi)
        for (m,t,k),v in rows.items():
            n=current.get((m,t),{}).get(k)
            need(n is not None and math.isclose(n,v,rel_tol=0,abs_tol=1e-9),
                 f"Conflicting existing history in {lo}..{hi}; no overwrite permitted")
        lines=[]
        for (m,t),v in sorted(current.items()):
            # Partial successful writes are safe: only write missing fields.
            missing={k:x for k,x in v.items() if (m,t,k) not in rows}
            if missing:lines.append(lp(q,m,t,missing))
        batches.append((lo,hi,lines))
    return batches
def apply(q,root,points,a,b):
    token=(root/"secrets/history_writer").read_text().strip()
    need(bool(token),"History writer token missing")
    batches=preflight(q,token,points,a,b)
    total=sum(len(lines) for _,_,lines in batches)
    print(f"Validated {total} new/partial points, identical existing fields skipped. Target: {BUCKET}.")
    if not total:return
    need(input("Write historical points only? Type IMPORT: ")=="IMPORT","Cancelled")
    endpoint="write?"+parse.urlencode({"org":q["influx_org"],"bucket":BUCKET,"precision":"s"})
    for lo,hi,lines in batches:
        # Resume is safe after uncertainty: preflight checks identical existing fields.
        for i in range(0,len(lines),1000):
            with influx_post(q,endpoint,token,"\n".join(lines[i:i+1000]),"text/plain","application/json") as res:
                need(res.status==204,"Unexpected InfluxDB write status")
        print(f"Imported through {hi}: {len(lines)} points",flush=True)
    print("History import finished. Local energy and 5-minute buckets were not modified.")
def main():
    os.umask(0o077)
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root",type=Path,default=Path(__file__).resolve().parent)
    s=ap.add_subparsers(dest="command",required=True)
    d=s.add_parser("download");d.add_argument("start",type=local_day);d.add_argument("end",type=local_day);d.add_argument("export_dir",type=Path)
    for cmd in ("plan","apply"):
        p=s.add_parser(cmd);p.add_argument("export_dir",type=Path)
        p.add_argument("--battery-installed-date",type=local_day,help="If known, mask battery profile before this date and fill missing battery totals with zero only before it.")
    args=ap.parse_args()
    root=args.root.expanduser()
    q=settings(root)
    if args.command=="download":
        need(sys.stdin.isatty(),"Cloud download requires interactive terminal");download(q,args.export_dir.expanduser(),args.start,args.end);return
    a,b,points,stats=prepare(q,args.export_dir.expanduser(),args.battery_installed_date)
    print("History plan:",a,b,{m:sum(k[0]==m for k in points) for m in MEASUREMENTS},stats)
    if args.command=="apply":
        need(sys.stdin.isatty(),"Import requires interactive terminal")
        with (root/".history-import.lock").open("a") as lock:
            try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise ValueError("Another history import is active") from None
            apply(q,root,points,a,b)
    else:print("Plan only; no network or database changes.")
if __name__=="__main__":
    try:main()
    except (ValueError,KeyError,TypeError,OSError) as exc:raise SystemExit(str(exc)) from None
