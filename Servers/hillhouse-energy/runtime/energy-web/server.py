import os,time,csv,json,datetime as dt,threading,base64,hmac,math,sys
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs,quote
from html import escape
from runtime_config import load,org_query
from collections import OrderedDict
CFG=load()
TZ=ZoneInfo(CFG['timezone'])
PV=CFG['pv_factor']
LOCATION=CFG['location']
INVERTER=CFG['inverter']
START_YEAR=CFG['history_start_year']
CUTOVER=dt.date.fromisoformat(CFG['history_cutover_date'])
URL='http://hillhouse-influxdb:8086/api/v2/query?org='+org_query(CFG)
RAW=['power_1','power_2','power_3','power_4','ct_total','internal_total','power_total','power','soc']
ENERGY=['pv_raw','consum','import','export','incarcare','descarcare','seconds','soc_seconds']
def query(flux):
    req=Request(URL,flux.encode(),{'Content-Type':'application/vnd.flux','Accept':'application/csv','Authorization':'Token '+TOKEN})
    with urlopen(req,timeout=40) as f:
        header=None
        for line in csv.reader(x.decode() for x in f):
            if not line or line[0].startswith('#'):continue
            if 'error' in line:raise RuntimeError('Flux error')
            if '_value' in line:header=line;continue
            if not header:raise RuntimeError('CSV')
            row=dict(zip(header,line))
            if row['_value'] and math.isfinite(float(row['_value'])):yield row
def stamp(s):return dt.datetime.fromisoformat(s.replace('Z','+00:00')).timestamp()
def raw(a,b,live=False):
    q=f'''from(bucket:"energy") |> range(start:{int(a)},stop:{int(b)})
 |> filter(fn:(r)=>r.location=="{LOCATION}" and r.inverter=="{INVERTER}" and (
 (r._measurement=="deye_grid" and (r._field=="ct_total" or r._field=="internal_total")) or
 (r._measurement=="deye_load" and r._field=="power_total") or
 (r._measurement=="deye_battery" and (r._field=="power" or r._field=="soc")) or
 (r._measurement=="deye_pv_raw" and r._field =~ /^power_[1-4]$/)))'''
    if not live:q+=' |> aggregateWindow(every:1m,fn:mean,createEmpty:false,timeSrc:"_start")'
    data={}
    for r in query(q+' |> keep(columns:["_time","_field","_value"])'):
        data.setdefault(stamp(r['_time']),{})[r['_field']]=float(r['_value'])
    for t,r in sorted(data.items()):
        if not all(k in r for k in RAW):continue
        p1,p2,p3,p4,g,internal,load,bat,soc=map(r.get,RAW)
        if not 0<=soc<=100:continue
        yield t,[(p1+p2+p3+p4)*PV,max(0,load+g-internal),g,bat,soc,load,max(0,g-internal)]
def live():
    now=int(time.time())
    return max(raw(now-45,now+1,True),default=(0,None))
def archive(a,b,key):
    q=f'''from(bucket:"energy_5m") |> range(start:{a},stop:{b})
 |> filter(fn:(r)=>r.location=="{LOCATION}" and r._measurement=="hillhouse_kwh_v1")'''
    q+=(' |> group(columns:["'+key+'","_field"]) |> sum()' if key else ' |> keep(columns:["_time","_field","_value"])')
    data={}
    for r in query(q):
        k=r[key] if key else int(stamp(r['_time']))
        data.setdefault(k,{})[r['_field']]=float(r['_value'])
    for k,r in sorted(data.items()):
        if all(x in r for x in ENERGY) and r['seconds']>0:
            vals=list(map(r.get,ENERGY));vals[0]*=PV
            yield k,vals
def midnight(d):return int(dt.datetime.combine(d,dt.time(),TZ).timestamp())
def bounds(mode,d):
    if mode==0:return d,d+dt.timedelta(days=1)
    if mode==1:
        s=d.replace(day=1)
        return s,(s+dt.timedelta(days=32)).replace(day=1)
    return dt.date(d.year if mode==2 else START_YEAR,1,1),dt.date((d.year if mode==2 else dt.datetime.now(TZ).year)+1,1,1)

def cloud(a,b,m):
    """History importer: Deye profile in kW, daily energy counters in kWh."""
    measurement='daily' if m else 'profile'
    fields='pv consum import export incarcare descarcare' if m else 'pv consum grid bat soc'
    q=f'from(bucket:"energy_history") |> range(start:{a},stop:{b}) |> filter(fn:(r)=>r.location=="{LOCATION}" and r._measurement=="{measurement}") |> keep(columns:["_time","_field","_value"])'
    data={}
    for r in query(q):
        data.setdefault(int(stamp(r['_time'])),{})[r['_field']]=float(r['_value'])
    return {t:[v.get(k) for k in fields.split()] for t,v in data.items()}
def sum_fields(rows,n):
    if not rows:return None
    return [round(sum(v[i] for v in rows),4) if all(v[i] is not None for v in rows) else None for i in range(n)]
def history(mode,d):
    lo,hi=bounds(mode,d)
    cut=CUTOVER
    if lo>=cut:return original(mode,d)
    a,b=midnight(lo),midnight(min(cut,hi))
    days=cloud(a,b,1)
    totals=sum_fields(list(days.values()),6)
    if mode==0:
        data=cloud(a,b,0)
        slots=range(a,b,300)
        return dict(labels=[dt.datetime.fromtimestamp(t,TZ).strftime('%H:%M') for t in slots],
                    rows=[data.get(t) for t in slots],totals=totals+[0] if totals is not None else None,
                    step='5 min',start=str(lo),duration=b-a,
                    source=f'Deye Cloud · {len(data)}/{len(slots)} puncte · 5 min' if data else 'Fără date importate')
    rec={}
    for t,v in days.items():
        key=dt.datetime.fromtimestamp(t,TZ).strftime(['','%Y-%m-%d','%Y-%m','%Y'][mode])
        rec.setdefault(key,[]).append(v)
    # Strictly disjoint day ranges: imports before cutover, local archive on/after.
    local_count=0
    if hi>cut:
        for key,v in archive(midnight(cut),midnight(hi),['','day','month','year'][mode]):
            rec.setdefault(key,[]).append(v[:6]);local_count+=1
    rec={k:sum_fields(v,6) for k,v in rec.items()}
    labels=([str(lo+dt.timedelta(days=i)) for i in range((hi-lo).days)] if mode==1 else [f'{lo.year}-{i:02}' for i in range(1,13)] if mode==2 else sorted(rec))
    total=sum_fields(list(rec.values()),6)
    sources=[]
    if days:sources.append(f'Deye Cloud · {len(days)} zile disponibile')
    if local_count:sources.append('Arhivă locală din '+str(cut))
    return dict(labels=labels,rows=[rec.get(k) for k in labels],
                totals=total+[0] if total is not None else None,
                step='zi',start=str(lo),duration=midnight(hi)-a,
                source=' · '.join(sources) if sources else 'Fără date')

def original(mode,d):
    lo,hi=bounds(mode,d);a,b=midnight(lo),midnight(hi)
    now=int(time.time());key=[None,'day','month','year'][mode]
    records=dict(archive(a,b,key))
    totals=[round(sum(x[i] for x in records.values()),4) for i in range(7)] if records else None
    if mode:
        labels=([str(lo+dt.timedelta(days=i)) for i in range((hi-lo).days)] if mode==1 else
                [f'{lo.year}-{i:02}' for i in range(1,13)] if mode==2 else sorted(records))
        rows=[records[k][:6] if k in records else None for k in labels]
        res='5 min'
    else:
        cut=(now-90*86400)//300*300+300
        points={}
        for t,v in records.items():
            if t>=cut:continue
            p,c,i,e,ch,dis,sec,ss=v
            points[t]=[p*3600/sec,c*3600/sec,(i-e)*3600/sec,(dis-ch)*3600/sec,ss/sec]
        if b>cut and a<=now:
            for t,v in raw(max(a,cut),min(now+1,b)):
                points[int(t)]=[x/1000 for x in v[:4]]+[v[4]]
        slots=list(range(a,min(b,cut),300))+list(range(max(a,cut),b,60))
        labels=[dt.datetime.fromtimestamp(t,TZ).strftime('%H:%M') for t in slots]
        rows=[points.get(t) for t in slots]
        res='1 min' if cut<=a else '5 min' if cut>=b else '5 / 1 min'
    return dict(labels=labels,rows=rows,totals=totals,step=res,start=str(lo),duration=b-a)
def render_index():
    t=Path('index.html').read_text(encoding='utf-8')
    for key in ('site_title','site_subtitle','battery_label','extra_load_label'):
        t=t.replace('%%'+key.upper()+'%%',escape(CFG[key]))
    t=t.replace('%%TIMEZONE%%',escape(CFG['timezone']))
    t=t.replace('%%TIMEZONE_JS%%',json.dumps(CFG['timezone']))
    t=t.replace('%%CUTOVER_JS%%',json.dumps(str(CUTOVER)))
    t=t.replace('%%START_YEAR%%',str(START_YEAR))
    return t.encode()
cache=OrderedDict()
locks=[threading.Lock(),threading.Lock()]
def cached(k,ttl,fn):
    hist=k!='live'
    with locks[hist]:
        store=cache if hist else recent
        if k not in store or time.monotonic()-store[k][0]>=ttl:
            data=json.dumps(fn(),allow_nan=False,separators=(',',':')).encode()
            store[k]=(time.monotonic(),data)
            if len(store)>24:store.popitem(last=False)
        return store[k][1]
recent=OrderedDict()
import secrets
from http.cookies import SimpleCookie
login_lock=threading.Lock()
failures={}
class Handler(BaseHTTPRequestHandler):
    def redirect(self,cookie=None):
        self.send_response(303)
        self.send_header('Location','/hh/')
        if cookie:self.send_header('Set-Cookie','hh_session='+cookie+'; Path=/hh/; HttpOnly; SameSite=Lax')
        self.send_header('Cache-Control','no-store')
        self.end_headers()
    def login(self,msg=''):
        html="""<!doctype html><html lang="ro"><meta charset=utf-8><meta name="viewport" content="width=device-width,initial-scale=1"><title>Hillhouse Energy</title>
<style>body{background:#f1f5fa;color:#172e47;font:16px system-ui;margin:0;padding:12vh 18px}form{background:white;border-radius:22px;padding:24px;max-width:330px;margin:auto}input,button{box-sizing:border-box;font:inherit;width:100%;margin:6px 0 16px;padding:12px;border:1px solid #d5dfeb;border-radius:10px}button{background:#1567cc;color:white}input[type=checkbox]{width:auto}small{color:#536780}</style>
<form method=post action="/hh/login"><h2>Hillhouse Energy</h2><p>MESSAGE</p><label>Utilizator<input name=username autocomplete=username autocapitalize=none required value="WEB_USER"></label><label>Parolă<input name=password type=password autocomplete=current-password required></label><label><input type=checkbox name=remember checked> Rămân conectat 30 de zile</label><button>Conectare</button><small>Acces local · Hillhouse</small></form></html>"""
        self.reply(200,html.replace('MESSAGE',escape(msg)).replace('WEB_USER',escape(CFG['web_username'])).encode(),'text/html')
    def sign(self,x):return hmac.digest(AUTH,x.encode(),'sha256').hex()
    def valid(self):
        try:
            jar=SimpleCookie(self.headers.get('Cookie',''))
            t,n,s=jar['hh_session'].value.split('.')
            return int(t)>time.time() and hmac.compare_digest(s,self.sign(t+'.'+n))
        except Exception:return False
    def do_POST(self):
        if self.headers.get('Origin') not in (None,'http://'+self.headers.get('Host','')):return self.reply(403,b'{}')
        if self.path=='/hh/logout':return self.redirect('gone; Max-Age=0')
        if self.path!='/hh/login':return self.reply(404,b'{}')
        try:size=int(self.headers.get('Content-Length','0'))
        except ValueError:size=0
        if not 0<size<=4096:return self.reply(400,b'{}')
        f=parse_qs(self.rfile.read(size).decode(errors='replace'))
        cred=f.get('username',[''])[0]+':'+f.get('password',[''])[0]
        ip=self.client_address[0]
        now=int(time.time())
        with login_lock:
            attempts=[x for x in failures.get(ip,[]) if x>now-300]
            if len(attempts)>=8:return self.login('Încearcă din nou peste 5 minute.')
            if not hmac.compare_digest(b'Basic '+base64.b64encode(cred.encode()),AUTH):
                failures[ip]=attempts+[now]
                return self.login('Utilizator sau parolă incorectă.')
            failures.pop(ip,None)
        ttl=2592000 if 'remember' in f else 43200
        x=str(now+ttl)+'.'+secrets.token_hex(16)
        self.redirect(x+'.'+self.sign(x)+('; Max-Age='+str(ttl) if 'remember' in f else ''))
    def log_message(self,*a):pass
    def reply(self,status,data,mime='application/json'):
        self.send_response(status)

        self.send_header('Content-Type',mime+'; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Length',str(len(data)))
        self.end_headers();self.wfile.write(data)
    def do_GET(self):
        u=urlsplit(self.path)
        if u.path in ('/','/hh'):return self.redirect()
        if not self.valid():
            if u.path=='/hh/':return self.login()
            return self.reply(401,b'{}')
        if not u.path.startswith('/hh/'):return self.reply(404,b'{}')
        u=u._replace(path=u.path[3:])
        try:
            if u.path=='/':return self.reply(200,render_index(),'text/html')
            if u.path=='/live':return self.reply(200,cached('live',2,live))
            if u.path=='/history':
                try:
                    args=parse_qs(u.query)
                    m=int(args['m'][0]);d=dt.date.fromisoformat(args['d'][0])
                    if m not in range(4) or not START_YEAR<=d.year<=2100:raise ValueError()
                except (KeyError,ValueError):return self.reply(400,b'{}')
                return self.reply(200,cached((m,bounds(m,d)),[45,120,300,600][m],lambda:history(m,d)))
            self.reply(404,b'{}')
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception as e:
            print('Query error',type(e).__name__,getattr(e,'code',''),flush=True)
            self.reply(502,b'{}')
if __name__=='__main__':
    TOKEN=Path('/run/token').read_text().strip()
    AUTH=b'Basic '+base64.b64encode(CFG['web_username'].encode()+b':'+Path('/run/password').read_bytes().strip())
    if '--check' in sys.argv:
        print('Live:', 'OK' if live()[1] else 'no recent sample')
        for m in range(4):
            h=history(m,dt.datetime.now(TZ).date())
            print(['Day','Month','Year','Total'][m],sum(x is not None for x in h['rows']),'points')
    else:ThreadingHTTPServer(('0.0.0.0',8787),Handler).serve_forever()

