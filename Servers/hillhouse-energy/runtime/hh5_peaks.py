#!/usr/bin/env python3
"""Hillhouse v2. Python 3.9+, stdlib. Run from monitoring directory."""
import csv,datetime as dt,fcntl,json,math,os,re,sys,time,urllib.request as http,urllib.error
from pathlib import Path
from runtime_config import load,org_query
CFG=load()
BASE=CFG['influx_url']+'/api/v2/'
ORG=org_query(CFG)
LOCATION=CFG['location']
INVERTER=CFG['inverter']
DST='energy_5m'
SEC=Path('secrets')
MARK=Path('.hillhouse5-peaks-next')
KEEP=7305*86400
def key(name):return (SEC/name).read_text().strip()
def request(endpoint,token,data=None,typ='application/json',accept='application/json'):
    if isinstance(data,dict):data=json.dumps(data).encode()
    if isinstance(data,str):data=data.encode()
    req=http.Request(BASE+endpoint,data=data,headers={'Authorization':'Token '+token,'Content-Type':typ,'Accept':accept})
    try:return http.build_opener(http.ProxyHandler({})).open(req,timeout=180)
    except urllib.error.HTTPError as e:raise SystemExit('HTTP %s at %s'%(e.code,endpoint))
def rows(q,token):
    with request('query?org='+ORG,token,q,'application/vnd.flux','application/csv') as response:
        header=None
        for line in csv.reader(x.decode() for x in response):
            if not line or line[0].startswith('#'):continue
            if 'error' in line or 'reference' in line:raise RuntimeError('Flux returned error')
            if '_time' in line:header=line;continue
            if not header:raise RuntimeError('Unexpected query result')
            yield dict(zip(header,line))
def stamp(s):return int(dt.datetime.fromisoformat(s.replace('Z','+00:00')).timestamp()*1000)
def query(bucket,start,end):
    return f'''from(bucket: "{bucket}") |> range(start: {start}, stop: {end})
      |> filter(fn: (r) => r.location == "{LOCATION}" and r.inverter == "{INVERTER}" and r._measurement =~ /^deye_/)'''
def aggregate(records):
    groups={}
    for row in records:
        m,f=row['_measurement'],row['_field']
        if not all(re.fullmatch('[a-zA-Z0-9_]+',v) for v in (m,f)):raise ValueError('Unexpected field')
        ms=stamp(row['_time']); t=ms//300000*300
        x=float(row['_value'])
        if not math.isfinite(x):raise ValueError('Invalid sample')
        k=(t,m,f)
        a=groups.setdefault(k,[0,0,x,x,ms,ms])
        a[0]+=x;a[1]+=1
        if x<a[2] or (x==a[2] and ms<a[4]):a[2],a[4]=x,ms
        if x>a[3] or (x==a[3] and ms<a[5]):a[3],a[5]=x,ms
    points={}
    for (t,m,f),(s,n,lo,hi,lt,ht) in groups.items():
        fields=points.setdefault((t,m),{})
        fields.update({f:s/n,f+'_min':lo,f+'_max':hi,f+'_count':n,f+'_min_at_ms':lt,f+'_max_at_ms':ht})
    return points
def compute(a,b,token):
    return aggregate(rows(query('energy',a,b)+' |> keep(columns: ["_time","_field","_measurement","_value"])',token))
def write(points,token):
    lines=[]
    for (t,m),fields in sorted(points.items()):
        values=','.join(f+'='+str(float(v)) for f,v in fields.items())
        lines.append(f'{m},location={LOCATION},inverter={INVERTER} {values} {t}')
    if lines:
        with request('write?org='+ORG+'&bucket='+DST+'&precision=s',token,'\n'.join(lines),'text/plain') as resp:
            if resp.status!=204:raise RuntimeError('Unexpected write response')
    return len(lines)
def run(check=False):
    worker=key('hh5_worker')
    end=(int(time.time())-60)//300*300
    if check:
        a=end-3600
        points=compute(a,end,worker)
        actual={(stamp(r['_time'])//1000,r['_field']):float(r['_value']) for r in rows(query(DST,a,end)+' |> filter(fn: (r) => r._measurement == "deye_grid" and r._field =~ /^ct_total/)',key('hh5_worker'))}
        count=0
        for (t,m),v in sorted(points.items()):
            if m!='deye_grid' or 'ct_total' not in v:continue
            for field in ('ct_total','ct_total_min','ct_total_max','ct_total_count','ct_total_max_at_ms','ct_total_min_at_ms'):
                if not math.isclose(actual.get((t,field),math.nan),v[field],abs_tol=1e-6):raise SystemExit('Mismatch: '+str(t)+' '+field+'; run sync then check again')
            count+=1
            print(dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat(),'UTC | min/mean/max W:',v['ct_total_min'],round(v['ct_total'],2),v['ct_total_max'],'samples:',v['ct_total_count'])
        if not count:raise SystemExit('No complete grid windows in last hour. Check HC3 and wait for next closed interval.')
        print('CHECK OK',count);return
    if MARK.exists():
        a=max(end-90*86400,int(MARK.read_text())-600)
    else:
        q=query('energy',end-90*86400,end)+' |> filter(fn: (r) => r._measurement == "deye_grid" and r._field == "ct_total") |> first()'
        first=[stamp(x['_time'])//300000*300 for x in rows(q,worker)]
        if not first:
            print('Waiting for first complete local grid interval; collector not reporting yet.');return
        a=min(first)
    while a<end:
        b=min(a+3600,end)
        n=write(compute(a,b,worker),worker)
        print('SYNC',a,b,'points:',n,flush=True)
        tmp=MARK.with_suffix('.tmp');tmp.write_text(str(b));tmp.replace(MARK)
        a=b
if __name__=='__main__':
    os.umask(0o077)
    lock=open('.hillhouse5-peaks.lock','a')
    fcntl.flock(lock,fcntl.LOCK_EX)
    cmd=sys.argv[1] if len(sys.argv)>1 else ''
    if cmd=='setup':raise SystemExit('Use installer')
    elif cmd in ('sync','check'):run(cmd=='check')
    else:raise SystemExit('Use setup, sync or check')
