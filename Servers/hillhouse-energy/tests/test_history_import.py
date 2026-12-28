#!/usr/bin/env python3
"""Synthetic test cases only; no real household data and no network calls."""
import datetime as dt, importlib.util, json, tempfile
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location("history_import",Path(__file__).resolve().parents[1]/"history-import.py")
h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)

def put(path,obj):path.write_text(json.dumps(obj))
with tempfile.TemporaryDirectory() as d:
    p=Path(d);cfg={"timezone":"Europe/Bucharest","influx_org":"Example","location":"test",
      "history_cutover_date":"2027-01-01","influx_url":"http://127.0.0.1:8086"}
    put(p/"settings.json",cfg);q=h.settings(p)
    # Calendar DST conversion remains exact.
    assert h.midnight(dt.date(2026,3,30),q["tz"])-h.midnight(dt.date(2026,3,29),q["tz"])==23*3600
    assert h.midnight(dt.date(2026,10,26),q["tz"])-h.midnight(dt.date(2026,10,25),q["tz"])==25*3600
    a,b=dt.date(2026,10,25),dt.date(2026,10,26)
    t=h.midnight(a,q["tz"])
    out=p/"export";out.mkdir()
    put(out/"manifest.json",{"version":1,"station_id":123,"timezone":q["timezone"],"start":str(a),"end":str(b)})
    day={"year":2026,"month":10,"day":25,"generationValue":12.5,"consumptionValue":14.0,"purchaseValue":3.0,"gridValue":1.5,"chargeValue":2.0,"dischargeValue":2.2}
    put(out/f"2_{a}_{b}.json",[day,dict(day,day=24),dict(day,day=26,chargeValue=None)])
    row={"timeStamp":float(t),"generationPower":1500,"consumptionPower":3200,"wirePower":1700,"batteryPower":-250,"batterySOC":42}
    put(out/f"1_{a}_{a}.json",[row,dict(row,timeStamp=t+300,wirePower=None,purchasePower=500,gridPower=1200),dict(row,timeStamp=t+301),dict(row,timeStamp=t+600,wirePower=None,purchasePower=500),dict(row,timeStamp=t+86400+3600)])
    put(out/f"1_{b}_{b}.json",[])
    start,end,pts,stats=h.prepare(q,out)
    assert (start,end)==(a,b)
    assert pts["daily",t]=={"pv":12.5,"consum":14.0,"import":3.0,"export":1.5,"incarcare":2.0,"descarcare":2.2}
    assert pts["profile",t]=={"pv":1.5,"consum":3.2,"grid":1.7,"bat":-0.25,"soc":42.0}
    assert pts["profile",t+300]["grid"]==-0.7
    assert "grid" not in pts["profile",t+600]
    assert stats=={"missing_daily":1,"missing_profile_files":0,"off_grid":1,"out_of_range":2}
    _,_,pre,_=h.prepare(q,out,dt.date(2026,11,1))
    assert "bat" not in pre["profile",t] and "soc" not in pre["profile",t]
    assert pre["daily",h.midnight(b,q["tz"])]["incarcare"]==0
    # Fresh/identical re-import/idempotent partial retry, no overwriting changed rows.
    with patch.object(h,"existing",return_value={}):
        lines=h.preflight(q,"fixture",pts,a,b)[0][2]
        assert len(lines)==len(pts)
        assert any("grid=-0.7" in s for s in lines)
    existing={(m,t,k):v for (m,t),fields in pts.items() for k,v in fields.items()}
    with patch.object(h,"existing",return_value=existing):
        assert h.preflight(q,"fixture",pts,a,b)[0][2]==[]
    sample=next(iter(existing))
    with patch.object(h,"existing",return_value={sample:existing[sample]+1}):
        try:h.preflight(q,"fixture",pts,a,b)
        except ValueError as e:assert "no overwrite" in str(e)
        else:raise AssertionError("conflict not detected")
    with patch.object(h,"existing",return_value={sample:existing[sample]}):
        assert len(h.preflight(q,"fixture",pts,a,b)[0][2])==len(pts)
    try:h.date_range(a,dt.date(2027,1,1),q)
    except ValueError:pass
    else:raise AssertionError("overlap with local dates not detected")
    h.private_write(p/"exclusive.json",{"test":True})
    try:h.private_write(p/"exclusive.json",{"test":False})
    except ValueError:pass
    else:raise AssertionError("File overwritten")
print("History PASS: DST calendar, daily/5m units, missing/ambiguous data, overlap refusal, partial retry and local file protection")
