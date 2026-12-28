#!/usr/bin/env python3
"""Fresh DB initialization via authenticated local API; no passwords in argv/logs."""
import datetime as dt, json, os, sys, time
from pathlib import Path
from urllib.request import Request,build_opener,ProxyHandler
from urllib.error import HTTPError,URLError
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from runtime_config import load
BASE=Path(__file__).parent
CFG=load()
ROOT=CFG["influx_url"]
SECRETS=BASE/"secrets"
KEEP_5M=7305*86400
KEEP_RAW=90*86400
UID="hillhouse-local-flux"
def api(path,token=None,body=None):
    data=None if body is None else json.dumps(body).encode()
    headers={"Content-Type":"application/json","Accept":"application/json"}
    if token:headers["Authorization"]="Token "+token
    req=Request(ROOT+path,data=data,headers=headers)
    try:
        with build_opener(ProxyHandler({})).open(req,timeout=10) as r:
            return json.load(r) if r.status!=204 else None
    except HTTPError as e:raise RuntimeError(f"Influx HTTP {e.code}: {path.split('?')[0]}") from None
def write(p,data,mode=0o600):
    p.parent.mkdir(parents=True,exist_ok=True)
    with p.open("x",encoding="utf-8") as f:f.write(data)
    p.chmod(mode)
def wait():
    for _ in range(90):
        try:
            if api("/health").get("status")=="pass" and api("/api/v2/setup").get("allowed") is False:return
        except (RuntimeError,URLError,TimeoutError):pass
        time.sleep(2)
    raise RuntimeError("InfluxDB setup not healthy after 3 minutes; inspect its logs locally")
def retention(bucket):
    return sum(int(x.get("everySeconds",0)) for x in bucket.get("retentionRules",[]))
def initialize():
    wait()
    admin=(SECRETS/"influx_token").read_text().strip()
    if not admin:raise RuntimeError("Missing setup token")
    orgs=api("/api/v2/orgs?"+urlencode({"org":CFG["influx_org"]}),admin)["orgs"]
    if len(orgs)!=1 or orgs[0]["name"]!=CFG["influx_org"]:raise RuntimeError("Unexpected organization")
    org=orgs[0]["id"]
    existing=api("/api/v2/buckets?"+urlencode({"orgID":org,"limit":100}),admin)["buckets"]
    buckets={x["name"]:x for x in existing}
    desired={"energy":KEEP_RAW,"energy_5m":KEEP_5M,"energy_history":0}
    if "energy" not in buckets:raise RuntimeError("Missing initialized raw energy bucket")
    for name,keep in desired.items():
        if name not in buckets:
            rules=[] if not keep else [{"type":"expire","everySeconds":keep}]
            buckets[name]=api("/api/v2/buckets",admin,dict(orgID=org,name=name,retentionRules=rules))
        elif retention(buckets[name])!=keep:
            raise RuntimeError("Existing retention mismatch for "+name+"; no automatic change")
    scopes={"collector_token":[("energy","write")],
            "hh5_worker":[("energy","read"),("energy_5m","read"),("energy_5m","write")],
            "hh5_web":[(name,"read") for name in desired],
            "grafana_token":[(name,"read") for name in desired],
            "history_writer":[("energy_history","read"),("energy_history","write")]}
    for name,scope in scopes.items():
        p=SECRETS/name
        # The fresh setup may be manually resumed after an interrupted bootstrap.
        # Token files already written remain unchanged; verify their scope below.
        expected={(bucket,action) for bucket,action in scope}
        if p.exists():
            token=p.read_text().strip()
            if token==admin or not token:raise RuntimeError("Unsafe existing token file "+name)
            records=api("/api/v2/authorizations?"+urlencode({"orgID":org}),admin).get("authorizations",[])
            auth=[a for a in records if a.get("token")==token]
            ids={v["id"]:k for k,v in buckets.items()}
            actual={(ids.get(x["resource"].get("id")),x["action"]) for x in auth[0]["permissions"]} if len(auth)==1 else set()
            if actual!=expected:raise RuntimeError("Existing token scope mismatch: "+name)
            continue
        perms=[{"action":action,"resource":{"type":"buckets","id":buckets[bucket]["id"],"orgID":org}} for bucket,action in scope]
        auth=api("/api/v2/authorizations",admin,dict(orgID=org,permissions=perms,description="Hillhouse "+name))
        token=auth.get("token")
        if not token or token==admin:raise RuntimeError("No restricted token received: "+name)
        write(p,token+"\n")
    generate_grafana((SECRETS/"grafana_token").read_text().strip())
    print("InfluxDB buckets and restricted role tokens prepared.")
def selector(measurement,fields,inv=True):
    ids=f'r.location=="{CFG["location"]}"'
    if inv:ids+=f' and r.inverter=="{CFG["inverter"]}"'
    return ' |> filter(fn:(r)=>'+ids+f' and r._measurement=="{measurement}" and ('+' or '.join(f'r._field=="{f}"' for f in fields)+'))\n'
def grafana_dashboard_files():
    cut=dt.datetime.combine(dt.date.fromisoformat(CFG["history_cutover_date"]),dt.time(),ZoneInfo(CFG["timezone"])).astimezone(dt.timezone.utc).isoformat().replace("+00:00","Z")
    local=f'r.location=="{CFG["location"]}" and r.inverter=="{CFG["inverter"]}"'
    pv=float(CFG["pv_factor"])
    raw_filter=f''' |> filter(fn:(r)=>{local} and (
       (r._measurement=="deye_grid" and (r._field=="ct_total" or r._field=="internal_total")) or
       (r._measurement=="deye_load" and r._field=="power_total") or
       (r._measurement=="deye_battery" and (r._field=="power" or r._field=="soc")) or
       (r._measurement=="deye_pv_raw" and r._field =~ /^power_[1-4]$/)))
       |> filter(fn:(r)=>r._time>=cutover and r._time>=rawcut)
       |> aggregateWindow(every:v.windowPeriod,fn:mean,createEmpty:false)
       |> group() |> pivot(rowKey:["_time"],columnKey:["_field"],valueColumn:"_value")'''
    header=f'import "date"\ncutover=time(v:"{cut}")\nrawcut=date.sub(d:90d,from:now())\n'
    day=[]
    components=[
        ("Solar PV","pv","(r.power_1+r.power_2+r.power_3+r.power_4)*"+str(pv),"r.pv_raw*"+str(pv)+"*3600000.0/r.seconds",["power_1","power_2","power_3","power_4"],["pv_raw","seconds"],1000.0,"watt"),
        ("Household consumption","consum","r.power_total+r.ct_total-r.internal_total","r.consum*3600000.0/r.seconds",["power_total","ct_total","internal_total"],["consum","seconds"],1000.0,"watt"),
        ("Grid · import + / export −","grid","r.ct_total",'(r["import"]-r["export"])*3600000.0/r.seconds',["ct_total"],["import","export","seconds"],1000.0,"watt"),
        ("Battery · discharge + / charge −","bat","r.power","(r.descarcare-r.incarcare)*3600000.0/r.seconds",["power"],["incarcare","descarcare","seconds"],1000.0,"watt"),
        ("Battery SOC","soc","r.soc","r.soc_seconds/r.seconds",["soc"],["soc_seconds","seconds"],1.0,"percent"),
    ]
    for title,field,expr,archive_expr,rawfields,arcfields,scale,unit in components:
        raw_exists=" and ".join("exists r."+f for f in rawfields)
        arc_exists=" and ".join('exists r["'+f+'"]' for f in arcfields)
        q=(header+'live=from(bucket:"energy") |> range(start:v.timeRangeStart,stop:v.timeRangeStop)\n'+raw_filter+
            f' |> filter(fn:(r)=>{raw_exists}) |> map(fn:(r)=>({{_time:r._time,_value:float(v:{expr})}}))\n'+
            'arch=from(bucket:"energy_5m") |> range(start:v.timeRangeStart,stop:v.timeRangeStop)\n'+selector("hillhouse_kwh_v1",arcfields,False)+
            f' |> filter(fn:(r)=>r._time>=cutover and r._time<rawcut) |> group() |> pivot(rowKey:["_time"],columnKey:["_field"],valueColumn:"_value") |> filter(fn:(r)=>{arc_exists} and r.seconds>0.0) |> map(fn:(r)=>({{_time:r._time,_value:float(v:{archive_expr})}}))\n'+
            'cloud=from(bucket:"energy_history") |> range(start:v.timeRangeStart,stop:v.timeRangeStop)\n'+selector("profile",[field],False)+
            f' |> filter(fn:(r)=>r._time<cutover) |> map(fn:(r)=>({{_time:r._time,_value:float(v:r._value)*{scale}}}))\n'+
            'union(tables:[live,arch,cloud]) |> group() |> sort(columns:["_time"])')
        day.append((title,q,unit))
    fields=["pv_raw","consum","import","export","incarcare","descarcare"]
    cloudfields=["pv","consum","import","export","incarcare","descarcare"]
    period_header=f'import "timezone"\noption location=timezone.location(name:"{CFG["timezone"]}")\ncutover=time(v:"{cut}")\n'
    period=(period_header+'localData=from(bucket:"energy_5m") |> range(start:v.timeRangeStart,stop:v.timeRangeStop)\n'+selector("hillhouse_kwh_v1",fields,False)+
            f' |> filter(fn:(r)=>r._time>=cutover) |> map(fn:(r)=>({{r with _field:if r._field=="pv_raw" then "pv" else r._field,_value:if r._field=="pv_raw" then r._value*{pv} else r._value}}))\n'+
            'cloud=from(bucket:"energy_history") |> range(start:v.timeRangeStart,stop:v.timeRangeStop)\n'+selector("daily",cloudfields,False)+
            ' |> filter(fn:(r)=>r._time<cutover)\nunion(tables:[localData,cloud]) |> group(columns:["_field"])')
    period_panels=[("Energy by day · local + imported",period+' |> aggregateWindow(every:1d,fn:sum,createEmpty:false)',"kwatth"),
                   ("Energy totals over selected range",period+' |> sum()',"kwatth")]
    advanced=[]
    for title,m,fields,unit in [
        ("Grid · 5m extrema","deye_grid",["ct_total","ct_total_min","ct_total_max"],"watt"),
        ("Battery · 5m power extrema","deye_battery",["power","power_min","power_max"],"watt"),
        ("Load · 5m extrema","deye_load",["power_total","power_total_min","power_total_max"],"watt"),
        ("PV channels · 5m averages (raw)","deye_pv_raw",["power_1","power_2","power_3","power_4"],"watt")]:
        q='from(bucket:"energy_5m") |> range(start:v.timeRangeStart,stop:v.timeRangeStop)\n'+selector(m,fields)
        if m=="deye_pv_raw":q+=f' |> map(fn:(r)=>({{r with _value:r._value*{pv}}}))'
        advanced.append((title,q,unit))
    def dashboard(title,uid,panels,from_,refresh):
        p=[]
        for i,(name,q,unit) in enumerate(panels,1):
            p.append({"id":i,"title":name,"type":"timeseries" if "totals over" not in name else "stat",
                      "datasource":{"type":"influxdb","uid":UID},"gridPos":{"h":9,"w":12,"x":12*((i-1)%2),"y":9*((i-1)//2)},
                      "targets":[{"refId":"A","query":q,"datasource":{"type":"influxdb","uid":UID}}],
                      "fieldConfig":{"defaults":{"unit":unit,"custom":{"spanNulls":False}},"overrides":[]},"options":{}})
        return {"title":title,"uid":uid,"schemaVersion":39,"version":1,"timezone":CFG["timezone"],
                "time":{"from":from_,"to":"now"},"refresh":refresh,"panels":p}
    return {
        "day.json":dashboard("Hillhouse · Day","hillhouse-portable-day",day,"now/d","30s"),
        "period.json":dashboard("Hillhouse · Period","hillhouse-portable-period",period_panels,"now-30d","5m"),
        "advanced.json":dashboard("Hillhouse · Advanced","hillhouse-portable-advanced",advanced,"now-24h","1m")}
def generate_grafana(token):
    root=BASE/"grafana"
    # JSON is valid YAML, Grafana provisioning accepts .yaml files.
    ds={"apiVersion":1,"datasources":[{"name":"Hillhouse Energy","uid":UID,"type":"influxdb",
        "access":"proxy","url":"http://hillhouse-influxdb:8086","isDefault":True,"editable":False,
        "jsonData":{"version":"Flux","organization":CFG["influx_org"],"defaultBucket":"energy","timeInterval":"10s"},
        "secureJsonData":{"token":token}}]}
    provider={"apiVersion":1,"providers":[{"name":"Hillhouse","orgId":1,"folder":"Hillhouse",
        "type":"file","disableDeletion":True,"allowUiUpdates":False,"options":{"path":"/var/lib/grafana/dashboards"}}]}
    def save(p,data,mode=0o600):
        text=json.dumps(data,indent=2)+"\n"
        if p.exists():
            if p.read_text()!=text:raise RuntimeError("Existing Grafana provisioning differs; manual review")
        else:write(p,text,mode)
    save(root/"provisioning"/"datasources"/"hillhouse.yaml",ds)
    save(root/"provisioning"/"dashboards"/"hillhouse.yaml",provider,0o644)
    for name,dash in grafana_dashboard_files().items():save(root/"dashboards"/name,dash,0o644)
    for p in (root,root/"provisioning",root/"provisioning"/"dashboards",root/"provisioning"/"datasources",root/"dashboards"):
        p.chmod(0o755)
if __name__=="__main__":
    os.umask(0o077)
    try:initialize()
    except (RuntimeError,URLError,KeyError,ValueError) as e:
        print("Database bootstrap failed:",type(e).__name__,str(e) if isinstance(e,RuntimeError) else "",file=sys.stderr)
        raise SystemExit(1)
