#!/usr/bin/env python3
"""Experimental read-only Solarman V5 collector for a verified HV register family.

Register map from the previously validated SUN-25K-SG01HP3-AM2-EU QA.
Other Deye models/firmware, especially low-voltage models, require separate maps.
"""
import argparse,json,ipaddress,math,os,re,signal,sys,time
from pathlib import Path
from urllib import request,parse,error

PROFILE="SUN-25K-SG01HP3-AM2-EU"
BLOCKS=((586,10),(598,28),(630,40),(672,12))
def need(condition,message):
    if not condition:raise ValueError(message)
def signed16(x):
    return x-65536 if x>=32768 else x
def input_config(root):
    p=root/"collector.json"
    cfg=json.loads(p.read_text())
    need(cfg.get("profile")==PROFILE,"Unsupported or unverified register profile")
    ip=ipaddress.ip_address(cfg["logger_ip"])
    need(ip.version==4 and ip.is_private and not ip.is_loopback and not ip.is_unspecified,"Private LAN IPv4 required")
    serial=cfg["logger_serial"]
    need(type(serial)==int and 0<serial<2**32,"Invalid logger serial")
    need(type(cfg["port"])==int and 1<=cfg["port"]<=65535,"Invalid TCP port")
    need(type(cfg["slave_id"])==int and 1<=cfg["slave_id"]<=247,"Invalid Modbus slave ID")
    need(type(cfg["interval"])==int and 5<=cfg["interval"]<=10,"Interval must be 5–10 seconds")
    return cfg
def read_blocks(client):
    data={}
    for address,count in BLOCKS:
        # Only Modbus function 03, never write/register control method.
        words=client.read_holding_registers(address,count)
        need(isinstance(words,(list,tuple)) and len(words)==count,"Incomplete register block")
        need(all(type(v)==int and 0<=v<=65535 for v in words),"Invalid register word")
        data.update((address+i,v) for i,v in enumerate(words))
    return data
def convert(r,pv_factor,capacity=None):
    """Preserve raw PV scaling for downstream configured factor."""
    need(pv_factor in (1,10),"PV scaling must be explicitly 1 or 10")
    v=[r[i]*0.1 for i in (598,599,600)]
    need(all(0<=x<=310 for x in v),"Grid voltages outside expected 3-phase HV profile; verify meter/register map")
    soc=r[588];need(0<=soc<=100,"SOC outside expected register range")
    grid,ct,grid_total=[signed16(r[i]) for i in (607,619,625)]
    bpower=signed16(r[590])*10
    bvolt=r[587]*0.1;bcurrent=signed16(r[591])*0.01
    pv=[r[i] for i in range(672,676)]
    need(all(x!=65535 for x in pv) and sum(pv)*pv_factor<=100000,"Invalid PV registers/scaling")
    loads=[signed16(r[i]) for i in (650,651,652)]
    d={"deye_grid":dict(zip(("voltage_l1","voltage_l2","voltage_l3"),v)),
       "deye_load":{"power_l1":loads[0],"power_l2":loads[1],"power_l3":loads[2],"power_total":signed16(r[653]),"non_load_delta":ct-grid},
       "deye_battery":{"soc":soc,"voltage":bvolt,"current":bcurrent,"power":bpower,"calculated_power":bvolt*bcurrent,"temperature_raw":r[586]},
       "deye_pv_raw":{"power_"+str(i+1):x for i,x in enumerate(pv)},
       "deye_system":{"gen_power_raw":signed16(r[667]),"communication":1}}
    if capacity is not None:
        need(isinstance(capacity,(int,float)) and math.isfinite(capacity) and capacity>0,"Invalid battery capacity")
        d["deye_battery"]["nominal_energy"]=capacity*soc/100
    g=d["deye_grid"]
    g.update(voltage_avg=sum(v)/3,voltage_spread=max(v)-min(v),internal_total=grid,ct_total=ct,power_total=grid_total)
    for i in range(3):
        g[f"internal_l{i+1}"]=signed16(r[604+i])
        g[f"ct_l{i+1}"]=signed16(r[616+i])
        g[f"power_l{i+1}"]=signed16(r[622+i])
        d["deye_load"][f"non_load_l{i+1}"]=signed16(r[616+i])-signed16(r[604+i])
    for i in range(4):
        d["deye_pv_raw"][f"voltage_{i+1}"]=r[676+2*i]
        d["deye_pv_raw"][f"current_{i+1}"]=r[677+2*i]
    return d
def make_body(q,data,ts):
    for k in ("location","inverter"):
        need(re.fullmatch(r"[A-Za-z0-9_-]+",q[k]),"Invalid series tag")
    tags=f"location={q['location']},inverter={q['inverter']}"
    return "\n".join(f"{m},{tags} "+",".join(f"{k}={float(v):.6f}" for k,v in sorted(fields.items()))+f" {ts}" for m,fields in data.items())
def write(root,q,data):
    u=parse.urlsplit(q["influx_url"])
    need(u.scheme=="http" and u.hostname in ("127.0.0.1","localhost") and not u.username and not u.password,"Collector requires local Influx URL")
    token=(root/"secrets/collector_token").read_text().strip();need(bool(token),"Collector writer token missing")
    url=q["influx_url"].rstrip("/")+"/api/v2/write?"+parse.urlencode({"org":q["influx_org"],"bucket":"energy","precision":"s"})
    body=make_body(q,data,int(time.time())).encode()
    class NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self,*a,**k):return None
    r=request.Request(url,data=body,headers={"Authorization":"Token "+token,"Content-Type":"text/plain"},method="POST")
    try:
        with request.build_opener(request.ProxyHandler({}),NoRedirect).open(r,timeout=5) as res:need(res.status==204,"Unexpected Influx response")
    except error.HTTPError as e:raise ValueError(f"Influx HTTP {e.code}") from None
def connect(cfg):
    from pysolarmanv5 import PySolarmanV5
    return PySolarmanV5(cfg["logger_ip"],cfg["logger_serial"],port=cfg["port"],mb_slave_id=cfg["slave_id"],socket_timeout=5,auto_reconnect=False,verbose=False)
def close(client):
    try:client.disconnect()
    except Exception:pass
def probe(root,cfg,q):
    c=connect(cfg)
    try:
        data=convert(read_blocks(c),q["pv_factor"],cfg.get("battery_capacity_kwh"))
        print(json.dumps(data,indent=2))
        print("PV scaled W:",sum(data["deye_pv_raw"][f"power_{i}"] for i in range(1,5))*q["pv_factor"])
        print("Read-only probe; no database write. Compare voltage, signed grid/battery power, PV and SOC with the inverter before enabling.")
    finally:close(c)
def run(root,cfg,q):
    active=True
    def halt(*_):
        nonlocal active;active=False
    signal.signal(signal.SIGTERM,halt);signal.signal(signal.SIGINT,halt)
    c=None;failures=0
    while active:
        begin=time.monotonic()
        try:
            if c is None:c=connect(cfg)
            data=convert(read_blocks(c),q["pv_factor"],cfg.get("battery_capacity_kwh"))
            write(root,q,data)
            if failures:print("Collection recovered",flush=True)
            failures=0
        except Exception as e:
            failures+=1
            # Avoid logging exception contents that could disclose serial/IP/secret.
            print(f"Collection failed ({type(e).__name__}); no fabricated sample",flush=True)
            if c is not None:close(c);c=None
        delay=max(0,cfg["interval"]-(time.monotonic()-begin)) if not failures else min(60,5*2**min(failures,4))
        until=time.monotonic()+delay
        while active and time.monotonic()<until:time.sleep(min(0.5,max(0,until-time.monotonic())))
    if c is not None:close(c)
def main():
    os.umask(0o077)
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command",choices=("probe","run"))
    ap.add_argument("--root",type=Path,default=Path(__file__).resolve().parent)
    args=ap.parse_args();root=args.root
    q=json.loads((root/"settings.json").read_text())
    cfg=input_config(root)
    if args.command=="probe":probe(root,cfg,q)
    else:run(root,cfg,q)
if __name__=="__main__":
    try:main()
    except (ValueError,KeyError,OSError) as exc:raise SystemExit(str(exc)) from None
