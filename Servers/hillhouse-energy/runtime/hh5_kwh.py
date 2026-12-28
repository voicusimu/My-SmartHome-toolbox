"""Complement to hillhouse_peaks.py. Run from ~/hillhouse/monitoring."""
import datetime as dt, fcntl, os, sys, time, math
from pathlib import Path
from zoneinfo import ZoneInfo
import hh5_peaks as h
TZ=ZoneInfo(h.CFG["timezone"])
CUR=Path('.hillhouse5-kwh-next')
MEAS='hillhouse_kwh_v1'
KEYS=('ct_total','internal_total','load','battery','soc','power_1','power_2','power_3','power_4')
def samples(a,b,token):
    q=h.query('energy',a-15,b+16)+''' |> filter(fn: (r) =>
      (r._measurement=="deye_grid" and (r._field=="ct_total" or r._field=="internal_total")) or
      (r._measurement=="deye_load" and r._field=="power_total") or
      (r._measurement=="deye_battery" and (r._field=="power" or r._field=="soc")) or
      (r._measurement=="deye_pv_raw" and r._field =~ /^power_[1-4]$/))
      |> keep(columns: ["_measurement","_field","_time","_value"])'''
    data={}
    for r in h.rows(q,token):
        k={'power_total':'load','power':'battery'}.get(r['_field'],r['_field'])
        data.setdefault(h.stamp(r['_time'])/1000,{})[k]=float(r['_value'])
    return sorted(data.items())
def integrate(data,a,b):
    # Piecewise constant power. No interpolation through long acquisition gaps.
    out={}
    for (t,r),(next_t,_) in zip(data,data[1:]):
        if not 0<next_t-t<=15 or any(k not in r or not math.isfinite(r[k]) for k in KEYS):continue
        g=r['ct_total'];bat=r['battery'];load=r['load']
        if not 0<=r['soc']<=100:continue
        values={'pv_raw':sum(r['power_'+str(i)] for i in range(1,5)),
                'consum':max(0,load+g-r['internal_total']),'import':max(g,0),'export':max(-g,0),
                'incarcare':max(-bat,0),'descarcare':max(bat,0)}
        t=max(a,t)
        while t<min(b,next_t):
            slot=int(t//300)*300
            stop=min(b,next_t,slot+300)
            seconds=stop-t
            p=out.setdefault(slot,dict(seconds=0.,soc_seconds=0.))
            p['seconds']+=seconds;p['soc_seconds']+=r['soc']*seconds
            for k,v in values.items():p[k]=p.get(k,0.)+v*seconds/3600000
            t=stop
    return out
def sync(token,end):
    if CUR.exists():a=max(end-90*86400,int(CUR.read_text())-600)
    else:
        q=h.query('energy',end-90*86400,end)+' |> filter(fn:(r)=>r._measurement=="deye_grid" and r._field=="ct_total") |> first()'
        a=min((h.stamp(r['_time'])//300000*300 for r in h.rows(q,token)),default=end)
    while a<end:
        b=min(end,a+3600)
        data=samples(a,b,token);p=integrate(data,a,b); lines=[]
        if data and not p and len(data)>4:raise SystemExit('No valid samples. Check raw fields / gaps.')
        for slot,v in sorted(p.items()):
            d=dt.datetime.fromtimestamp(slot,TZ)
            tags=d.strftime('year=%Y,month=%Y-%m,day=%Y-%m-%d')
            fields=','.join(k+'='+str(x) for k,x in v.items())
            lines.append(f'{MEAS},location={h.LOCATION},{tags} {fields} {slot}')
        if lines:
            with h.request('write?org='+h.ORG+'&bucket='+h.DST+'&precision=s',token,'\n'.join(lines),'text/plain') as res:
                if res.status!=204:raise RuntimeError('Write failed')
        print('kWh sync',a,b,len(lines),'windows',flush=True)
        tmp=CUR.with_suffix('.tmp');tmp.write_text(str(b));tmp.replace(CUR)
        a=b
def check(end):
    a=end-3600
    q=f'from(bucket:"{h.DST}") |> range(start:{a},stop:{end}) |> filter(fn:(r)=> r._measurement=="{MEAS}" and r.location=="{h.LOCATION}")'
    saved={(h.stamp(r['_time'])//1000,r['_field']):float(r['_value']) for r in h.rows(q,h.key('hh5_worker'))}
    data=integrate(samples(a,end,h.key('hh5_worker')),a,end)
    if not data:raise SystemExit('No valid samples in last hour')
    for t,p in sorted(data.items()):
        for k,v in p.items():
            if not math.isclose(v,saved.get((t,k),math.nan),abs_tol=1e-7):raise SystemExit('Mismatch: '+str(t)+' '+k+'; rerun sync/check')
        print(dt.datetime.fromtimestamp(t,TZ).isoformat(),'coverage %.1f%% | import %.3f kWh | export %.3f kWh'%(p['seconds']/3,p['import'],p['export']))
    print('KWH CHECK OK',len(data))
if __name__=='__main__':
    os.umask(0o077)
    lock=open('.hillhouse5-kwh.lock','a');fcntl.flock(lock,fcntl.LOCK_EX)
    end=(int(time.time())-60)//300*300
    sync(h.key('hh5_worker'),end)
    if '--check' in sys.argv:check(end)
