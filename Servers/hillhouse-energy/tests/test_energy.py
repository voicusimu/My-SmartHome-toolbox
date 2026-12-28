"""Offline regression and synthetic setup tests. Never contacts LAN/Docker."""
import datetime as dt
import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
from unittest.mock import patch
ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import configure
def check(cond,msg):
    if not cond:raise AssertionError(msg)
os.umask(0o077)
cfg=dict(pi_ip="192.168.10.2",hc3_ip="192.168.10.3",influx_port=18086,grafana_port=13000,
         web_port=18787,watch_port=18791,timezone="UTC",influx_org="ExampleOrg",location="site_1",
         inverter="model1",pv_factor=10,history_cutover_date="2025-03-01",history_start_year=2020,
         site_title="Solar & Co",site_subtitle="Synthetic test",battery_label="Example battery",
         extra_load_label="Non-LOAD est.",web_username="tester",grafana_user="grafana",
         influx_url="http://127.0.0.1:18086")
creds=dict(influx_username="test",influx_password="SYNTHETIC_123456789",grafana_password="SYNTHETIC_987654321",
           web_password="SYNTHETIC_TEST_PASS",influx_token="SYNTHETIC_ADMIN_TOKEN")
images={"influx":"influxdb:2","grafana":"grafana/grafana:latest","web":"python:3.12-slim-bookworm"}
old=pathlib.Path.cwd()
with tempfile.TemporaryDirectory() as t:
    dest=pathlib.Path(t)/"monitoring"
    configure.create(dest,cfg,creds,images)
    check(stat.S_IMODE(dest.stat().st_mode)==0o700,"runtime directory private")
    check(stat.S_IMODE((dest/"secrets"/"influx_token").stat().st_mode)==0o600,"token file private")
    check(json.loads((dest/"settings.json").read_text())==cfg,"parameterization")
    try:configure.create(dest,cfg,creds,images)
    except ValueError:pass
    else:raise AssertionError("existing destination overwritten")
    for p in dest.rglob("*.py"):compile(p.read_text(),str(p),"exec")
    os.chdir(dest)
    sys.path.insert(0,str(dest))
    import hh5_peaks as h
    import hh5_kwh as k
    import bootstrap_db as b
    check("site_1" in h.query("energy",0,300) and "model1" in h.query("energy",0,300),"Flux tags")
    check(h.ORG=="ExampleOrg","configured org")
    rec=[dict(_measurement="deye_grid",_field="ct_total",_time="1970-01-01T00:00:03Z",_value="1000"),
         dict(_measurement="deye_grid",_field="ct_total",_time="1970-01-01T00:00:06Z",_value="-500"),
         dict(_measurement="deye_grid",_field="ct_total",_time="1970-01-01T00:00:09Z",_value="200")]
    fields=h.aggregate(rec)[(0,"deye_grid")]
    check(fields["ct_total_min"]==-500 and fields["ct_total_max"]==1000 and fields["ct_total_count"]==3,"peak aggregation")
    check(fields["ct_total_min_at_ms"]==6000 and fields["ct_total_max_at_ms"]==3000,"peak timestamps")
    r=dict(ct_total=1000,internal_total=200,load=500,battery=-100,soc=60,power_1=20,power_2=20,power_3=30,power_4=30)
    a=k.integrate([(295,r),(305,r),(400,r)],290,420)
    check(set(a)=={0,300} and a[0]["seconds"]==5 and a[300]["seconds"]==5,"split at 5m boundary, skip long gap")
    check(abs(a[0]["import"]-1000*5/3600000)<1e-12 and a[0]["descarcare"]==0,"energy sign")
    check(abs(a[0]["incarcare"]-100*5/3600000)<1e-12,"battery charging energy")
    # Mock fresh Influx API, verify exact role permissions and dashboard provisioning.
    grants={}
    buckets=[{"name":"energy","id":"raw","retentionRules":[{"everySeconds":90*86400}]}]
    def api(path,token=None,body=None):
        check(token==creds["influx_token"],"admin only for bootstrap")
        if path.startswith("/api/v2/orgs?"):return {"orgs":[{"name":"ExampleOrg","id":"org"}]}
        if path.startswith("/api/v2/buckets?"):return {"buckets":list(buckets)}
        if path=="/api/v2/buckets":
            r={**body,"id":body["name"]+"_id"};buckets.append(r);return r
        if path=="/api/v2/authorizations":
            n=body["description"].removeprefix("Hillhouse ")
            grants[n]=body["permissions"]
            return {"token":"synthetic-role-"+n}
        raise AssertionError(path)
    with patch.object(b,"wait",lambda:None),patch.object(b,"api",api):b.initialize()
    check(len(grants)==5,"role count")
    keys={v["id"]:v["name"] for v in buckets}
    scopes={n:{(keys[x["resource"]["id"]],x["action"]) for x in perms} for n,perms in grants.items()}
    check(scopes["collector_token"]=={("energy","write")},"raw token scoped")
    check(scopes["history_writer"]=={("energy_history","read"),("energy_history","write")},"history token scoped")
    check(scopes["hh5_worker"]=={("energy","read"),("energy_5m","read"),("energy_5m","write")},"archive token scoped")
    check(all(a=="read" for _,a in scopes["grafana_token"]),"Grafana readonly")
    check(b.retention(buckets[1])==7305*86400 and b.retention(buckets[2])==0,"archive/history retention")
    for f in (dest/"grafana/dashboards").glob("*.json"):
        dash=json.loads(f.read_text());check(dash["panels"] and dash["timezone"]=="UTC","generated dashboard")
        for panel in dash["panels"]:
            q=panel["targets"][0]["query"]
            check("site_1" in q,"dashboard location tag")
            check("192.0.2." not in q and "deye25k" not in q and "2026-12-20" not in q,"owner-specific data removed")
    spec=importlib.util.spec_from_file_location("energy_server",dest/"energy-web/server.py")
    web=importlib.util.module_from_spec(spec);spec.loader.exec_module(web)
    os.chdir(dest/"energy-web")
    text=web.render_index().decode()
    check("Solar &amp; Co" in text and "%%" not in text,"escaped title/rendered placeholders")
    check("Cluj-Napoca" not in text and "61,44" not in text and "2025-02" not in text,"private UI facts removed")
    # Previous history always strictly before first local day; combine disjoint
    # aggregate ranges; never turn unknown values into zero.
    a=web.midnight(dt.date(2025,2,28));cut=web.midnight(dt.date(2025,3,1))
    row=[10.0,12.0,2.0,0.0,None,1.0]
    def cloud(begin,end,mode):
        check(end<=cut,"cloud cutoff")
        return {a:row} if mode else {a:[1.0,1.2,.2,-.1,None]}
    def archive(begin,end,key):
        check(begin>=cut,"local cutoff")
        yield "2025",[5,6,1,0,0,0,3600,100]
    with patch.object(web,"cloud",cloud),patch.object(web,"archive",archive):
        out=web.history(3,dt.date(2025,4,1))
        check(out["rows"]==[[15.0,18.0,3.0,0.0,None,1.0]],"mixed local/history values")
        check(out["totals"][4] is None,"unknown imported metric preserved")
        day=web.history(0,dt.date(2025,2,28))
        check(day["rows"][0][4] is None and len(day["rows"])==288,"cloud profile missing SOC truthful")
    with patch.object(web,"cloud",lambda *a:{}):
        day=web.history(0,dt.date(2025,2,28));check(day["totals"] is None and all(x is None for x in day["rows"]),"no history stays empty")
    if shutil.which("node"):
        js=text.split("<script>",1)[1].split("</script>",1)[0]
        subprocess.run(["node","--check","-"],input=js,text=True,check=True)
    os.chdir(old)
print("Energy setup, source syntax, token scopes, data math, history cutoff and UI tests PASS")
