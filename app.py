from __future__ import annotations
import os,re,sqlite3,threading,time,uuid,json
from zoneinfo import ZoneInfo
from datetime import datetime,date,time as dtime,timedelta
from pathlib import Path
from shift_history import ShiftHistory, bkk_now, resolve_view, normalize_mode, fingerprint, MODES
from thai_schedule import ThaiSchedules
import hmac
from flask import Flask,jsonify,render_template,request,send_from_directory
from openpyxl import load_workbook
from playwright.sync_api import sync_playwright
try:
 import psycopg
 from psycopg.rows import dict_row
except Exception:
 psycopg=None
 dict_row=None

BASE=Path(__file__).resolve().parent
DATA=Path(os.getenv('DATA_DIR',str(BASE/'data'))); DATA.mkdir(parents=True,exist_ok=True)
DB=DATA/'attendance.db'
TARGET='https://webapp.calcomp.co.th/att/'
VERSION='12.2.4-make-line-report'
BKK=ZoneInfo('Asia/Bangkok')
DATABASE_URL=os.getenv('DATABASE_URL','').strip()
AUTO_QUERY_TOKEN=os.getenv('AUTO_QUERY_TOKEN','').strip()
AUTO_GRACE_MINUTES=int(os.getenv('AUTO_GRACE_MINUTES','180'))
app=Flask(__name__)
app.config['MAX_CONTENT_LENGTH']=20*1024*1024
jobs={}; lock=threading.RLock(); query_run_lock=threading.Lock()
STARTED_AT=bkk_now().isoformat(timespec='seconds')

def log(msg): print(f'[ATT] {bkk_now().isoformat(timespec="seconds")} {msg}', flush=True)
from persistent_store import Store, DatabaseUnavailable
store=Store(DATABASE_URL, DB)
def db(): return store.tx()

class DepartmentConflict(ValueError): pass

def guard_department(c,emp,dept):
 # Serializes competing employee writes across connections/processes.
 c.write_lock()
 row=c.execute('SELECT department FROM employees WHERE employee_code=?',(emp,)).fetchone()
 if row and norm_dept(row['department'])!=dept:
  raise DepartmentConflict(f'{emp} already belongs to {row["department"]}. No data was moved or overwritten.')

@app.errorhandler(DatabaseUnavailable)
def database_unavailable(exc):
 return jsonify(ok=False,error='Database unavailable. Check DATABASE_URL and database status. No local fallback was used.'),503

@app.errorhandler(DepartmentConflict)
def department_conflict(exc):
 return jsonify(ok=False,error=str(exc)),409

@app.after_request
def protect_api_cache(response):
 if request.path.startswith('/api/'):
  response.headers['Cache-Control']='no-store, private'
 return response

def clean(v): return '' if v is None else str(int(v) if isinstance(v,float) and v.is_integer() else v).strip()
def norm_dept(v): return re.sub(r'[^A-Z0-9_-]+','-',clean(v).upper()).strip('-_')[:24]

def init():
 with db() as c:
  c.execute('CREATE TABLE IF NOT EXISTS employees(employee_code TEXT PRIMARY KEY,full_name TEXT,department TEXT,position TEXT,active INTEGER DEFAULT 1,updated_at TEXT)')
  c.execute("CREATE TABLE IF NOT EXISTS attendance(employee_code TEXT PRIMARY KEY,name_from_web TEXT,latest_datetime TEXT,status TEXT,query_at TEXT,scan_in TEXT DEFAULT '',scan_out TEXT DEFAULT '',raw_count INTEGER DEFAULT 0,ot_minutes INTEGER DEFAULT 0,work_date TEXT DEFAULT '')")
  c.execute('CREATE TABLE IF NOT EXISTS departments(code TEXT PRIMARY KEY,name TEXT,active INTEGER DEFAULT 1,updated_at TEXT)')
  ec={x[1] for x in c.execute('PRAGMA table_info(employees)')}
  for n in ('location_support','team_support','group_code','shift'):
   if n not in ec:c.execute(f"ALTER TABLE employees ADD COLUMN {n} TEXT DEFAULT ''")
  ac={x[1] for x in c.execute('PRAGMA table_info(attendance)')}
  for n in ('scan_in','scan_out','work_date'):
   if n not in ac:c.execute(f"ALTER TABLE attendance ADD COLUMN {n} TEXT DEFAULT ''")
  if 'raw_count' not in ac:c.execute('ALTER TABLE attendance ADD COLUMN raw_count INTEGER DEFAULT 0')
  if 'ot_minutes' not in ac:c.execute('ALTER TABLE attendance ADD COLUMN ot_minutes INTEGER DEFAULT 0')
  now=bkk_now().isoformat(timespec='seconds')
  # v8 and earlier had a department column but did not use it. Preserve the existing PE master.
  c.execute("UPDATE employees SET department='PE' WHERE TRIM(COALESCE(department,''))='' ")
  c.execute("INSERT OR IGNORE INTO departments(code,name,active,updated_at) VALUES('PE','PE',1,?)",(now,))
  for row in c.execute("SELECT DISTINCT department FROM employees WHERE TRIM(COALESCE(department,''))<>''"):
   d=norm_dept(row[0])
   if d:c.execute('INSERT OR IGNORE INTO departments(code,name,active,updated_at) VALUES(?,?,1,?)',(d,d,now))
init()

# ---------------------------
# V11 persistent auto-schedule store
# ---------------------------
DEFAULT_AUTO_SCHEDULE={
 'enabled':1,
 'weekdays':'0,1,2,3,4,5,6', # Monday=0 ... Sunday=6
 'day1_time':'08:15',
 'day2_time':'18:00',
 'night1_time':'20:15',
 'night_final_time':'06:00',
}
AUTO_SLOTS=(
 ('day1','day1_time','DAY','TODAY DAY'),
 ('day2','day2_time','DAY','TODAY DAY'),
 ('night1','night1_time','TONIGHT','TONIGHT'),
 ('night_final','night_final_time','LAST_NIGHT','NIGHT FINAL'),
)

def bkk_now(): return datetime.now(BKK)
def schedule_store_kind(): return 'postgres' if store.postgres else 'sqlite'

def _pg_conn(): return store.pg_tx()

def init_auto_store():
 if schedule_store_kind()=='postgres':
  with _pg_conn() as c:
   with c.cursor() as cur:
    cur.execute("""CREATE TABLE IF NOT EXISTS auto_schedules(
      department TEXT PRIMARY KEY,
      enabled BOOLEAN NOT NULL DEFAULT TRUE,
      weekdays TEXT NOT NULL DEFAULT '0,1,2,3,4,5,6',
      day1_time TEXT NOT NULL DEFAULT '08:15',
      day2_time TEXT NOT NULL DEFAULT '18:00',
      night1_time TEXT NOT NULL DEFAULT '20:15',
      night_final_time TEXT NOT NULL DEFAULT '06:00',
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    cur.execute("""CREATE TABLE IF NOT EXISTS auto_query_runs(
      department TEXT NOT NULL,
      slot_key TEXT NOT NULL,
      slot_date DATE NOT NULL,
      mode TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'claimed',
      job_id TEXT DEFAULT '',
      started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      finished_at TIMESTAMPTZ,
      message TEXT DEFAULT '',
      PRIMARY KEY(department,slot_key,slot_date))""")
  return
 with db() as c:
  c.execute("""CREATE TABLE IF NOT EXISTS auto_schedules(
    department TEXT PRIMARY KEY,enabled INTEGER NOT NULL DEFAULT 1,
    weekdays TEXT NOT NULL DEFAULT '0,1,2,3,4,5,6',
    day1_time TEXT NOT NULL DEFAULT '08:15',day2_time TEXT NOT NULL DEFAULT '18:00',
    night1_time TEXT NOT NULL DEFAULT '20:15',night_final_time TEXT NOT NULL DEFAULT '06:00',
    updated_at TEXT NOT NULL DEFAULT '')""")
  c.execute("""CREATE TABLE IF NOT EXISTS auto_query_runs(
    department TEXT NOT NULL,slot_key TEXT NOT NULL,slot_date TEXT NOT NULL,mode TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'claimed',job_id TEXT DEFAULT '',started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT DEFAULT '',message TEXT DEFAULT '',PRIMARY KEY(department,slot_key,slot_date))""")

def ensure_auto_schedule(dept):
 d=norm_dept(dept)
 if not d:return
 now=bkk_now().isoformat(timespec='seconds')
 if schedule_store_kind()=='postgres':
  with _pg_conn() as c:
   with c.cursor() as cur:
    cur.execute("""INSERT INTO auto_schedules(department,enabled,weekdays,day1_time,day2_time,night1_time,night_final_time,updated_at)
      VALUES(%s,FALSE,%s,%s,%s,%s,%s,NOW()) ON CONFLICT(department) DO NOTHING""",
      (d,DEFAULT_AUTO_SCHEDULE['weekdays'],DEFAULT_AUTO_SCHEDULE['day1_time'],DEFAULT_AUTO_SCHEDULE['day2_time'],DEFAULT_AUTO_SCHEDULE['night1_time'],DEFAULT_AUTO_SCHEDULE['night_final_time']))
  return
 with db() as c:
  c.execute("""INSERT OR IGNORE INTO auto_schedules(department,enabled,weekdays,day1_time,day2_time,night1_time,night_final_time,updated_at)
    VALUES(?,?,?,?,?,?,?,?)""",(d,0,DEFAULT_AUTO_SCHEDULE['weekdays'],DEFAULT_AUTO_SCHEDULE['day1_time'],DEFAULT_AUTO_SCHEDULE['day2_time'],DEFAULT_AUTO_SCHEDULE['night1_time'],DEFAULT_AUTO_SCHEDULE['night_final_time'],now))

def get_auto_schedule(dept):
 d=norm_dept(dept);ensure_auto_schedule(d)
 if schedule_store_kind()=='postgres':
  with _pg_conn() as c:
   with c.cursor() as cur:
    cur.execute('SELECT department,enabled,weekdays,day1_time,day2_time,night1_time,night_final_time,updated_at FROM auto_schedules WHERE department=%s',(d,))
    r=cur.fetchone()
 else:
  with db() as c:r=c.execute('SELECT department,enabled,weekdays,day1_time,day2_time,night1_time,night_final_time,updated_at FROM auto_schedules WHERE department=?',(d,)).fetchone()
 if not r:return None
 x=dict(r);x['enabled']=bool(x.get('enabled'));x['weekdays']=[int(z) for z in str(x.get('weekdays') or '').split(',') if str(z).strip().isdigit()]
 return x

def _valid_hhmm(v):
 try:
  datetime.strptime(clean(v),'%H:%M');return True
 except:return False

def save_auto_schedule(dept,payload):
 d=norm_dept(dept)
 if not d:return None
 times={k:clean(payload.get(k)) for k in ('day1_time','day2_time','night1_time','night_final_time')}
 for k,v in times.items():
  if not _valid_hhmm(v):raise ValueError(f'Invalid time for {k}: {v}. Use HH:MM')
 weekdays=payload.get('weekdays',list(range(7)))
 try:weekdays=sorted({int(x) for x in weekdays if 0<=int(x)<=6})
 except:raise ValueError('weekdays must be 0..6')
 if not weekdays:raise ValueError('Select at least one workday')
 enabled=bool(payload.get('enabled',True));wd=','.join(map(str,weekdays));now=bkk_now().isoformat(timespec='seconds')
 if schedule_store_kind()=='postgres':
  with _pg_conn() as c:
   with c.cursor() as cur:
    cur.execute("""INSERT INTO auto_schedules(department,enabled,weekdays,day1_time,day2_time,night1_time,night_final_time,updated_at)
      VALUES(%s,%s,%s,%s,%s,%s,%s,NOW()) ON CONFLICT(department) DO UPDATE SET enabled=EXCLUDED.enabled,weekdays=EXCLUDED.weekdays,day1_time=EXCLUDED.day1_time,day2_time=EXCLUDED.day2_time,night1_time=EXCLUDED.night1_time,night_final_time=EXCLUDED.night_final_time,updated_at=NOW()""",
      (d,enabled,wd,times['day1_time'],times['day2_time'],times['night1_time'],times['night_final_time']))
 else:
  with db() as c:c.execute("""INSERT INTO auto_schedules(department,enabled,weekdays,day1_time,day2_time,night1_time,night_final_time,updated_at)
    VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(department) DO UPDATE SET enabled=excluded.enabled,weekdays=excluded.weekdays,day1_time=excluded.day1_time,day2_time=excluded.day2_time,night1_time=excluded.night1_time,night_final_time=excluded.night_final_time,updated_at=excluded.updated_at""",
    (d,1 if enabled else 0,wd,times['day1_time'],times['day2_time'],times['night1_time'],times['night_final_time'],now))
 return get_auto_schedule(d)

def last_auto_run(dept):
 d=norm_dept(dept)
 if schedule_store_kind()=='postgres':
  with _pg_conn() as c:
   with c.cursor() as cur:
    cur.execute('SELECT department,slot_key,slot_date,mode,status,job_id,started_at,finished_at,message FROM auto_query_runs WHERE department=%s ORDER BY started_at DESC LIMIT 1',(d,));r=cur.fetchone()
 else:
  with db() as c:r=c.execute('SELECT department,slot_key,slot_date,mode,status,job_id,started_at,finished_at,message FROM auto_query_runs WHERE department=? ORDER BY started_at DESC LIMIT 1',(d,)).fetchone()
 if not r:return None
 x=dict(r)
 for k in ('slot_date','started_at','finished_at'):
  if x.get(k) is not None:x[k]=str(x[k])
 return x

def next_auto_run(sched,from_dt=None):
 if not sched or not sched.get('enabled'):return None
 now=from_dt or bkk_now();allowed=set(sched.get('weekdays') or [])
 cand=[]
 for off in range(0,8):
  d=(now+timedelta(days=off)).date()
  if d.weekday() not in allowed:continue
  for slot,key,mode,label in AUTO_SLOTS:
   hhmm=sched.get(key)
   if not _valid_hhmm(hhmm):continue
   tt=datetime.strptime(hhmm,'%H:%M').time();dt=datetime.combine(d,tt,tzinfo=BKK)
   if dt>now:cand.append((dt,slot,mode,label))
 if not cand:return None
 dt,slot,mode,label=min(cand,key=lambda x:x[0]);return {'at':dt.isoformat(timespec='minutes'),'slot_key':slot,'mode':mode,'label':label}

def _run_state(dept,slot_key,slot_date):
 if schedule_store_kind()=='postgres':
  with _pg_conn() as c:
   with c.cursor() as cur:
    cur.execute('SELECT * FROM auto_query_runs WHERE department=%s AND slot_key=%s AND slot_date=%s',(dept,slot_key,slot_date));r=cur.fetchone()
 else:
  with db() as c:r=c.execute('SELECT * FROM auto_query_runs WHERE department=? AND slot_key=? AND slot_date=?',(dept,slot_key,slot_date)).fetchone()
 return dict(r) if r else None

def claim_auto_run(dept,slot_key,slot_date,mode):
 now=bkk_now();r=_run_state(dept,slot_key,slot_date)
 if r:
  status=clean(r.get('status')).lower()
  if status=='done':return False
  if status in ('claimed','running'):
   try:
    st=datetime.fromisoformat(str(r.get('started_at')))
    if st.tzinfo is None:st=st.replace(tzinfo=BKK)
    if (now-st).total_seconds()<3600:return False
   except:pass
 if schedule_store_kind()=='postgres':
  with _pg_conn() as c:
   with c.cursor() as cur:
    cur.execute("""INSERT INTO auto_query_runs(department,slot_key,slot_date,mode,status,job_id,started_at,finished_at,message)
      VALUES(%s,%s,%s,%s,'claimed','',NOW(),NULL,'') ON CONFLICT(department,slot_key,slot_date) DO UPDATE SET mode=EXCLUDED.mode,status='claimed',job_id='',started_at=NOW(),finished_at=NULL,message=''""",(dept,slot_key,slot_date,mode))
 else:
  with db() as c:c.execute("""INSERT INTO auto_query_runs(department,slot_key,slot_date,mode,status,job_id,started_at,finished_at,message)
    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(department,slot_key,slot_date) DO UPDATE SET mode=excluded.mode,status='claimed',job_id='',started_at=excluded.started_at,finished_at='',message=''""",(dept,slot_key,slot_date,mode,'claimed','',now.isoformat(timespec='seconds'),'',''))
 return True

def complete_auto_run(dept,slot_key,slot_date,status,job_id='',message=''):
 status='done' if clean(status).lower()=='done' else 'error';now=bkk_now().isoformat(timespec='seconds')
 if schedule_store_kind()=='postgres':
  with _pg_conn() as c:
   with c.cursor() as cur:cur.execute('UPDATE auto_query_runs SET status=%s,job_id=%s,finished_at=NOW(),message=%s WHERE department=%s AND slot_key=%s AND slot_date=%s',(status,clean(job_id),clean(message)[:500],dept,slot_key,slot_date))
 else:
  with db() as c:c.execute('UPDATE auto_query_runs SET status=?,job_id=?,finished_at=?,message=? WHERE department=? AND slot_key=? AND slot_date=?',(status,clean(job_id),now,clean(message)[:500],dept,slot_key,slot_date))

def auto_token_ok(req):
 if not AUTO_QUERY_TOKEN:return False
 return hmac.compare_digest(req.headers.get('X-Auto-Query-Token',''),AUTO_QUERY_TOKEN)

init_auto_store()
with db() as _c:
 _dept_codes=[_r[0] for _r in _c.execute("SELECT code FROM departments WHERE active=1")]
for _code in _dept_codes:ensure_auto_schedule(_code)

history=ShiftHistory(store,clock=lambda:bkk_now())
history.init()
schedules=ThaiSchedules(store,clock=lambda:bkk_now(),grace=AUTO_GRACE_MINUTES)
schedules.init()
# Preserve rule times and history, disable legacy scheduling across departments.
with db() as _c:
 _c.execute('UPDATE schedule_profiles SET enabled=0 WHERE enabled<>0')
 _c.execute('UPDATE auto_schedules SET enabled=FALSE WHERE enabled=TRUE')
 log('Make-only scheduling: enabled profiles='+str(_c.execute('SELECT count(*) FROM schedule_profiles WHERE enabled<>0').fetchone()[0]))
schedules.roster=history.roster
jobs.update(history.previous_jobs())
for _jid,_job in jobs.items():
 if _job.get('status') in ('running','queued'):
  _job.update(status='error',finished_at=bkk_now().isoformat(timespec='seconds'),message='Server restarted. This job did not complete; retry is required.')
  history.save_job(_jid,_job)
  schedules.job_state(_jid,_job)


def ensure_department(code,name=None):
 d=norm_dept(code)
 if not d:return ''
 now=bkk_now().isoformat(timespec='seconds')
 with db() as c:
  c.write_lock()
  c.execute('INSERT INTO departments(code,name,active,updated_at) VALUES(?,?,1,?) ON CONFLICT(code) DO UPDATE SET name=COALESCE(NULLIF(excluded.name,\'\'),departments.name),active=1,updated_at=excluded.updated_at',(d,clean(name) or d,now))
 try: ensure_auto_schedule(d)
 except Exception as e: log(f'AUTO SCHEDULE INIT ERROR dept={d} {type(e).__name__}: {e}')
 return d

def normpos(v):
 s=clean(v); return {'op':'OP','staff':'Staff','engineer':'Engineer','supervisor':'Supervisor','manager':'Manager','vp':'VP'}.get(s.lower(),s.title() or 'Unknown')

def parse_dt(s):
 for f in ('%d/%m/%Y %H:%M:%S','%d/%m/%Y %H:%M'):
  try:return datetime.strptime(re.sub(r'\s+',' ',clean(s)),f)
  except:pass
 return None

def getrows(page):
 out=[]; rs=page.locator('table tbody tr'); rs=rs if rs.count() else page.locator('table tr')
 for i in range(rs.count()):
  cs=rs.nth(i).locator('td')
  if cs.count()>=4:out.append([clean(x) for x in cs.all_inner_texts()])
 return out

def workday_for_shift(shift, now=None, requested_work_date=None):
 if requested_work_date:
  try:return datetime.strptime(requested_work_date,'%Y-%m-%d').date()
  except:pass
 now=now or bkk_now()
 if clean(shift).upper()=='N' and now.time()<dtime(18,0): return now.date()-timedelta(days=1)
 return now.date()

def schedule(group,shift):
 g=clean(group).upper(); sh=clean(shift).upper()
 if sh=='N': return (dtime(19,40),dtime(4,40)) if g=='OP' else (dtime(20,0),dtime(5,40))
 return (dtime(7,40),dtime(16,40)) if g=='OP' else (dtime(8,0),dtime(17,40))

def choose(rs,emp,group='',shift='D',requested_work_date=None):
 valid=[]; name=''
 for r in rs:
  if len(r)<4 or clean(r[1]).upper()!=emp.upper():continue
  d=parse_dt(r[3]); name=name or clean(r[2])
  if d and d.year>=2020 and d.date()<=bkk_now().date()+timedelta(days=1):valid.append(d)
 if not valid:return None,'QUERY UNAVAILABLE',name,[],[],0,''
 wd=workday_for_shift(shift,requested_work_date=requested_work_date); sh=clean(shift).upper(); g=clean(group).upper(); start_t,end_t=schedule(g,sh)
 if sh=='N':
  window_start=datetime.combine(wd,dtime(16,0)); window_end=datetime.combine(wd+timedelta(days=1),dtime(12,0))
  rec=sorted(d for d in valid if window_start<=d<=window_end)
  ins=[d for d in rec if d.date()==wd and d.time()>=dtime(16,0)]
  outs=[d for d in rec if d.date()==wd+timedelta(days=1) and d.time()<=dtime(12,0)]
  scan_in=min(ins) if ins else None; scan_out=max(outs) if outs else None
  normal_end=datetime.combine(wd+timedelta(days=1),end_t)
 else:
  rec=sorted(d for d in valid if d.date()==wd)
  ins=[d for d in rec if d.time()<dtime(12,0)]
  outs=[d for d in rec if d.time()>=dtime(14,0)]
  scan_in=min(ins) if ins else None; scan_out=max(outs) if outs else None
  normal_end=datetime.combine(wd,end_t)
 if scan_in:
  if sh!='N' and g!='OP' and scan_in.time()<dtime(6,30): normal_end=datetime.combine(wd,dtime(14,40))
  gross=max(0,int((scan_out-normal_end).total_seconds()//60)) if scan_out else 0
  net=max(0,gross-30); ot=net if net>=60 else 0
  return max(rec),'PRESENT',name,[scan_in],[scan_out] if scan_out else [],ot,wd.strftime('%d/%m/%Y')
 past = wd < bkk_now().date()
 status = 'NO DATA FOR SHIFT' if past else 'NO SCAN TODAY'
 if not past and bkk_now().time()<start_t:status='NOT STARTED'
 return max(valid),status,name,[],[],0,wd.strftime('%d/%m/%Y')

def query_once(page,emp,group='',shift='D',timeout=12,requested_work_date=None):
 page.goto(TARGET,wait_until='domcontentloaded',timeout=30000)
 inp=page.locator('input').first; inp.wait_for(state='visible',timeout=10000); inp.fill(emp)
 btn=page.get_by_role('button',name=re.compile(r'^\s*GO\s*$',re.I)); btn=btn if btn.count() else page.locator('button,input[type=submit]').first
 try:btn.click(no_wait_after=True,timeout=5000)
 except:pass
 end=time.time()+timeout; rs=[]
 while time.time()<end:
  try:
   rs=getrows(page)
   if any(len(r)>=4 and clean(r[1]).upper()==emp.upper() for r in rs):break
  except:pass
  page.wait_for_timeout(300)
 sel,status,name,ins,outs,ot_minutes,work_date=choose(rs,emp,group,shift,requested_work_date)
 if not sel:
  try:
   body=re.sub(r'\s+',' ',page.locator('body').inner_text())[:300]
   log(f'NO ROWS emp={emp} url={page.url} title={page.title()} rows={len(rs)} body={body}')
  except Exception as e: log(f'NO ROWS emp={emp} debug_error={type(e).__name__}: {e}')
  return {'latest_datetime':'','status':'QUERY UNAVAILABLE','name_from_web':'','scan_in':'','scan_out':'','raw_count':0,'ot_minutes':0,'work_date':''}
 return {'latest_datetime':sel.strftime('%d/%m/%Y %H:%M:%S'),'status':status,'name_from_web':name,'scan_in':ins[0].strftime('%d/%m/%Y %H:%M:%S') if ins else '','scan_out':outs[0].strftime('%d/%m/%Y %H:%M:%S') if outs else '','raw_count':len(ins)+len(outs),'ot_minutes':ot_minutes,'work_date':work_date}

def setjob(j,**kw):
 with lock:
  if j not in jobs:return
  jobs[j].update(kw);state=dict(jobs[j])
 history.save_job(j,state)
 schedules.job_state(j,state)
 if not QUERY_PAUSED and kw.get('status')=='done' and state.get('work_date') and state.get('query_shift'):
  make_notify(state['work_date'],state['query_shift'],j)


def job_signature(department,mode,work_date,missing_only):
 return (norm_dept(department),clean(mode).upper(),clean(work_date),bool(missing_only))

def find_duplicate_job(department,mode,work_date,missing_only):
 sig=job_signature(department,mode,work_date,missing_only)
 with lock:
  for jid,j in jobs.items():
   if j.get('status') not in ('queued','running'): continue
   jsig=job_signature(j.get('department'),j.get('mode'),j.get('work_date'),j.get('missing_only'))
   if jsig==sig:
    return jid,dict(j)
 return '',None

class QueryStopped(Exception):pass

def require_running():
 if QUERY_PAUSED:raise QueryStopped()

def load_pause():
 with db() as c:
  c.execute('CREATE TABLE IF NOT EXISTS query_control (id INTEGER PRIMARY KEY,paused INTEGER NOT NULL)')
  c.execute('INSERT INTO query_control(id,paused) VALUES(1,1) ON CONFLICT(id) DO NOTHING')
  return bool(c.execute('SELECT paused FROM query_control WHERE id=1').fetchone()[0])

QUERY_PAUSED=load_pause()

@app.post('/api/query-control')
def query_control():
 global QUERY_PAUSED
 from itsdangerous import URLSafeTimedSerializer,BadSignature
 if request.headers.get('X-V12-Control')!='1' or not request.is_json:return jsonify(error='invalid_request'),400
 if not AUTO_QUERY_TOKEN:return jsonify(error='disabled'),403
 signer=URLSafeTimedSerializer(AUTO_QUERY_TOKEN,salt='query-control-v1')
 try:allowed=signer.loads(request.cookies.get('v12_control',''),max_age=31536000)=='control'
 except BadSignature:allowed=False
 device_action=(request.get_json() or {}).get('action')
 if device_action in ('remember','forget'):
  res=jsonify(remembered=allowed and device_action=='remember')
  res.headers['Cache-Control']='no-store'
  if device_action=='forget':
   res.delete_cookie('v12_control',path='/api/query-control',secure=True,httponly=True,samesite='Strict')
  elif allowed:
   res.set_cookie('v12_control',signer.dumps('control'),max_age=31536000,secure=True,httponly=True,samesite='Strict',path='/api/query-control')
  return res
 if not allowed and not auto_token_ok(request):return jsonify(error='auth'),401
 action=(request.get_json() or {}).get('action')
 if action not in ('pause','resume'):return jsonify(error='action'),400
 with lock:
  active=sum(j.get('status') in ('queued','running') for j in jobs.values())
  if action=='resume' and QUERY_PAUSED and active:return jsonify(error='stopping'),409
  paused=action=='pause'
  with db() as c:
   c.write_lock()
   c.execute('UPDATE query_control SET paused=? WHERE id=1',(int(paused),))
  QUERY_PAUSED=paused
  log('Query control paused='+str(paused)+' active='+str(active))
 res=jsonify(ok=True,paused=paused,active=active)
 res.set_cookie('v12_control',signer.dumps('control'),max_age=31536000,secure=True,httponly=True,samesite='Strict',path='/api/query-control')
 return res

def job_public(jid,j):
 x=dict(j);x['job_id']=jid
 return x

def runquery(j,query_shift='ALL',requested_work_date=None,missing_only=False,department='PE'):
 department=norm_dept(department)
 if query_run_lock.locked():
  setjob(j,status='queued',current='',message=f'{department} • Waiting for current department query to finish...')
 acquired=False
 try:
  while not acquired:
   require_running()
   acquired=query_run_lock.acquire(timeout=0.4)
  require_running()
  history.capture_today()
  wd=requested_work_date
  rows=history.records(department,wd,query_shift)
  if rows is None:raise ValueError('No saved roster for this date/shift. Historical attendance cannot be inferred from the latest Excel.')
  emps=[r for r in rows if not missing_only or r.get('status')!='PRESENT']
  setjob(j,status='running',total=len(emps),done=0,started_at=bkk_now().isoformat(timespec='seconds'),message=f'Checking {department} attendance...');results={};failed=[]
  if not emps:
   setjob(j,status='done',total=0,done=0,current='',finished_at=bkk_now().isoformat(timespec='seconds'),message=f'No active employees in {department} for this shift');return
  with sync_playwright() as p:
   headless=os.getenv('PLAYWRIGHT_HEADLESS','0')!='0'
   log(f'launch chromium headless={headless} display={os.getenv("DISPLAY","")} department={department} target={TARGET}')
   browser=p.chromium.launch(headless=headless,args=['--no-sandbox','--disable-dev-shm-usage','--disable-blink-features=AutomationControlled'])
   ctx=browser.new_context(ignore_https_errors=True,viewport={'width':1280,'height':900},locale='en-US',timezone_id='Asia/Bangkok',user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36')
   ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});");page=ctx.new_page()
   for i,e in enumerate(emps,1):
    require_running()
    emp=e['employee_code'];setjob(j,current=emp,done=i-1,message=f'{department} • Query {emp}')
    try:r=query_once(page,emp,e.get('group_code',''),e.get('shift','D'),requested_work_date=requested_work_date)
    except Exception as ex:
     log(f'QUERY ERROR dept={department} emp={emp} {type(ex).__name__}: {ex}')
     r={'latest_datetime':'','status':'QUERY UNAVAILABLE','name_from_web':'','scan_in':'','scan_out':'','raw_count':0,'ot_minutes':0,'work_date':''}
    results[emp]=r
    if r['status']=='QUERY UNAVAILABLE':failed.append(emp)
    setjob(j,done=i);time.sleep(.6)
   if failed:
    for k,emp in enumerate(failed,1):
     require_running()
     setjob(j,current=emp,message=f'{department} • Retry {k}/{len(failed)}: {emp}')
     try:
      page.wait_for_timeout(1500);ee=next((x for x in emps if x['employee_code']==emp),{});results[emp]=query_once(page,emp,ee.get('group_code',''),ee.get('shift','D'),15,requested_work_date)
     except Exception as ex:log(f'RETRY ERROR dept={department} emp={emp} {type(ex).__name__}: {ex}')
   ctx.close();browser.close()
  require_running()
  now=bkk_now().strftime('%d/%m/%Y %H:%M:%S');skipped=0
  with db() as c:
   c.write_lock()
   original={e['employee_code']:e for e in emps}
   current_roster={r['employee_code']:r for r in (history.roster(department,wd,query_shift,c) or [])}
   for emp,r in results.items():
    prior=original[emp];current=current_roster.get(emp)
    if not current or fingerprint(current)!=fingerprint(prior):
     skipped+=1;continue
    history.save_result(c,prior,wd,query_shift,r)
    if wd==bkk_now().date().isoformat():
     current=c.execute('SELECT * FROM employees WHERE employee_code=?',(emp,)).fetchone()
     if current and fingerprint(dict(current))==fingerprint(prior):
      c.execute('INSERT INTO attendance(employee_code,name_from_web,latest_datetime,status,query_at,scan_in,scan_out,raw_count,ot_minutes,work_date) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(employee_code) DO UPDATE SET name_from_web=excluded.name_from_web,latest_datetime=excluded.latest_datetime,status=excluded.status,query_at=excluded.query_at,scan_in=excluded.scan_in,scan_out=excluded.scan_out,raw_count=excluded.raw_count,ot_minutes=excluded.ot_minutes,work_date=excluded.work_date',(emp,r['name_from_web'],r['latest_datetime'],r['status'],now,r.get('scan_in',''),r.get('scan_out',''),r.get('raw_count',0),r.get('ot_minutes',0),r.get('work_date','')))
  newly_present=sum(1 for r in results.values() if r.get('status')=='PRESENT')
  msg=f'{department} • Rechecked {len(emps)} employee(s) • {newly_present} present' if missing_only else f'{department} attendance updated'
  setjob(j,status='done',current='',done=len(emps),total=len(emps),finished_at=bkk_now().isoformat(timespec='seconds'),message=msg+(' • master changed, skipped '+str(skipped) if skipped else ''),error_count=sum(r.get('status')=='QUERY UNAVAILABLE' for r in results.values()))
 except QueryStopped:
  setjob(j,status='cancelled',current='',finished_at=bkk_now().isoformat(timespec='seconds'),message='หยุดตรวจตามคำสั่ง • คงผลเดิมของแผนกนี้')
 except Exception as e:
  log(f'JOB ERROR dept={department} {type(e).__name__}: {e}');setjob(j,status='error',current='',finished_at=bkk_now().isoformat(timespec='seconds'),message=f'{type(e).__name__}: {e}')
 finally:
  try:
   if acquired:query_run_lock.release()
  except RuntimeError:pass

@app.get('/manifest.webmanifest')
def manifest(): return send_from_directory(BASE/'static','manifest.webmanifest',mimetype='application/manifest+json')
@app.get('/sw.js')
def sw(): return send_from_directory(BASE/'static','sw.js',mimetype='application/javascript')
@app.get('/api/health')
def health():
 store.ping()
 return jsonify(ok=True,version=VERSION,target=TARGET,headless=os.getenv('PLAYWRIGHT_HEADLESS','0')!='0',tz='Asia/Bangkok',utc_offset='+07:00',server_time=bkk_now().isoformat(timespec='seconds'),system_tz=os.getenv('TZ',''),four_views=list(MODES),history_from='12.1.3 upgrade; older unknown rosters are not inferred',started_at=STARTED_AT,query_busy=query_run_lock.locked(),schedule_store=schedule_store_kind(),data_store=store.kind,persistent_data=store.postgres,persistent_master=store.postgres,persistent_departments=store.postgres,persistent_schedule=store.postgres,auto_query_token_configured=bool(AUTO_QUERY_TOKEN),line_delivery_configured=bool(os.getenv('LINE_CHANNEL_ACCESS_TOKEN','').strip() and os.getenv('LINE_TARGET_ID','').strip()),line_delivery_enabled=False,automatic_scheduler='make_only',make_delivery_enabled=os.getenv('LINE_REPORT_MAKE_ENABLED','0')=='1',make_report_token_configured=len(os.getenv('LINE_REPORT_TOKEN','').strip())>=24)
@app.get('/')
def home():return render_template('index.html')

@app.get('/api/departments')
def departments_list():
 with db() as c:
  rows=[dict(x) for x in c.execute("SELECT d.code,d.name,d.active,COUNT(CASE WHEN e.active=1 THEN 1 END) employee_count FROM departments d LEFT JOIN employees e ON e.department=d.code WHERE d.active=1 GROUP BY d.code,d.name,d.active ORDER BY d.code")]
 return jsonify(ok=True,departments=rows)

@app.post('/api/departments')
def department_save():
 x=request.get_json(silent=True) or {};code=ensure_department(x.get('code'),x.get('name'))
 if not code:return jsonify(ok=False,error='Department code required'),400
 return jsonify(ok=True,code=code)

@app.get('/api/dashboard')
def dash():
 if request.args.get('view'):return four_dashboard()
 dept=norm_dept(request.args.get('department','')) or 'PE';loc=request.args.get('location','ALL');team=request.args.get('team','ALL');sh=request.args.get('shift','ALL');grp=request.args.get('group','ALL')
 wh=['e.active=1'];args=[]
 if dept!='ALL':wh.append('e.department=?');args.append(dept)
 if loc!='ALL':wh.append('e.location_support=?');args.append(loc)
 if team!='ALL':wh.append('e.team_support=?');args.append(team)
 if sh!='ALL':wh.append('e.shift=?');args.append(sh)
 if grp!='ALL':wh.append('e.group_code=?');args.append(grp)
 with db() as c:
  data=[dict(x) for x in c.execute(f"SELECT e.*,a.latest_datetime,a.scan_in,a.scan_out,a.status,a.query_at,a.ot_minutes,a.work_date FROM employees e LEFT JOIN attendance a ON a.employee_code=e.employee_code WHERE {' AND '.join(wh)} ORDER BY e.department,e.shift,e.location_support,e.team_support,e.employee_code",args)]
  base="active=1";base_args=[]
  if dept!='ALL':base+=' AND department=?';base_args.append(dept)
  locs=[x[0] for x in c.execute(f"SELECT DISTINCT location_support FROM employees WHERE {base} AND COALESCE(location_support,'')<>'' ORDER BY location_support",base_args)]
  teams=[x[0] for x in c.execute(f"SELECT DISTINCT team_support FROM employees WHERE {base} AND COALESCE(team_support,'')<>'' ORDER BY team_support",base_args)]
  deps=[dict(x) for x in c.execute("SELECT d.code,d.name,d.active,COUNT(CASE WHEN e.active=1 THEN 1 END) employee_count FROM departments d LEFT JOIN employees e ON e.department=d.code WHERE d.active=1 GROUP BY d.code,d.name,d.active ORDER BY d.code")]
 def stat(rows):
  out={'TOTAL':len(rows),'PRESENT':0,'NO SCAN TODAY':0,'QUERY UNAVAILABLE':0,'NOT CHECKED':0}
  for x in rows:
   st=x.get('status') or 'NOT CHECKED';st=st if st in out else 'NOT CHECKED';out[st]+=1
  return out
 def breakdown(rows,key):
  out={}
  for x in rows:
   k=clean(x.get(key)) or '(Not set)';v=out.setdefault(k,{'total':0,'present':0,'no_scan':0,'error':0,'not_checked':0});v['total']+=1
   st=x.get('status') or 'NOT CHECKED'
   if st=='PRESENT':v['present']+=1
   elif st=='NO SCAN TODAY':v['no_scan']+=1
   elif st=='QUERY UNAVAILABLE':v['error']+=1
   else:v['not_checked']+=1
  return out
 day=[x for x in data if clean(x.get('shift')).upper()=='D'];night=[x for x in data if clean(x.get('shift')).upper()=='N']
 bydept=breakdown(data,'department')
 return jsonify(ok=True,department=dept,departments=deps,employees=data,counts=stat(data),locations=locs,teams=teams,shift_counts={'D':stat(day),'N':stat(night)},by_department=bydept,by_location={'ALL':breakdown(data,'location_support'),'D':breakdown(day,'location_support'),'N':breakdown(night,'location_support')},by_team={'ALL':breakdown(data,'team_support'),'D':breakdown(day,'team_support'),'N':breakdown(night,'team_support')},last_query=max([x.get('query_at') or '' for x in data],default=''),current_night_work_date=workday_for_shift('N').strftime('%d/%m/%Y'),current_day_work_date=bkk_now().date().strftime('%d/%m/%Y'))

def four_dashboard():
 try:v=resolve_view(request.args.get('view','DAY'),bkk_now())
 except ValueError as exc:return jsonify(ok=False,error=str(exc)),400
 department=norm_dept(request.args.get('department','PE')) or 'PE'
 history.capture_today();missing=[];allrows=[]
 with db() as c:
  deps=[dict(r) for r in c.execute("SELECT d.code,d.name,d.active,COUNT(CASE WHEN e.active=1 THEN 1 END) employee_count FROM departments d LEFT JOIN employees e ON e.department=d.code WHERE d.active=1 GROUP BY d.code,d.name,d.active ORDER BY d.code")]
  for d in deps:
   if department!='ALL' and d['code']!=department:continue
   r=history.records(d['code'],v['work_date'],v['shift'],c)
   if r is None:missing.append(d['code'])
   else:allrows.extend(r)
 rows=allrows
 for key,arg in (('location_support','location'),('team_support','team'),('group_code','group')):
  val=request.args.get(arg,'ALL')
  if val!='ALL':rows=[r for r in rows if r.get(key)==val]
 def stat(data):
  out={k:0 for k in ('PRESENT','NO SCAN TODAY','QUERY UNAVAILABLE','NOT CHECKED','NO DATA FOR SHIFT','NOT STARTED')};out['TOTAL']=len(data)
  for r in data:out[r.get('status') if r.get('status') in out else 'NOT CHECKED']+=1
  return out
 def breakdown(data,key):
  out={}
  for r in data:
   k=clean(r.get(key)) or '(Not set)';x=out.setdefault(k,dict(total=0,present=0,no_scan=0,error=0,not_checked=0));x['total']+=1
   st=r.get('status');x['present' if st=='PRESENT' else 'no_scan' if st=='NO SCAN TODAY' else 'error' if st=='QUERY UNAVAILABLE' else 'not_checked']+=1
  return out
 day=[r for r in rows if r['shift']=='D'];night=[r for r in rows if r['shift']=='N']
 by=lambda key:{'ALL':breakdown(rows,key),'D':breakdown(day,key),'N':breakdown(night,key)}
 return jsonify(ok=True,department=department,view=v,views=[resolve_view(m,bkk_now()) for m in MODES],server_time=bkk_now().isoformat(timespec='seconds'),
  missing_rosters=missing,roster_known=not missing,departments=deps,employees=rows,counts=stat(rows),
  locations=sorted({r.get('location_support','') for r in allrows if r.get('location_support')}),teams=sorted({r.get('team_support','') for r in allrows if r.get('team_support')}),
  shift_counts={'D':stat(day),'N':stat(night)},by_department=breakdown(rows,'department'),by_location=by('location_support'),by_team=by('team_support'),
  last_query=max((r.get('query_at','') for r in rows),default=''),current_day_work_date=v['date_label'],current_night_work_date=v['date_label'])

@app.post('/api/upload-master')
def upload():
 # Old/cached clients must not bypass the preview + explicit confirmation flow.
 return jsonify(ok=False,code='PREVIEW_REQUIRED',error='อัปเดตหน้าเว็บก่อน: เลือก Excel → Preview → ยืนยันอัปโหลดทับ'),409

# Department-scoped browser backup/restore. This prevents one department from overwriting another.
@app.get('/api/state/export')
def state_export():
 dept=norm_dept(request.args.get('department',''))
 if not dept or dept=='ALL':return jsonify(ok=False,error='Specific department required'),400
 with db() as c:
  employees=[dict(x) for x in c.execute('SELECT employee_code,full_name,department,location_support,team_support,group_code,shift,active,updated_at FROM employees WHERE department=? ORDER BY active DESC,shift,location_support,employee_code',(dept,))]
  codes=[x['employee_code'] for x in employees]
  attendance=[]
  if codes:
   q=','.join('?'*len(codes));attendance=[dict(x) for x in c.execute(f'SELECT employee_code,name_from_web,latest_datetime,status,query_at,scan_in,scan_out,raw_count,ot_minutes,work_date FROM attendance WHERE employee_code IN ({q}) ORDER BY employee_code',codes)]
 return jsonify(ok=True,version=2,department=dept,exported_at=bkk_now().isoformat(timespec='seconds'),employees=employees,attendance=attendance)

@app.post('/api/state/restore')
def state_restore():
 x=request.get_json(silent=True) or {}
 try:
  result=recovery.import_pack(x)
  return jsonify(ok=True,department=norm_dept(x.get('department')),total=result['employees_in_file'],active=result['employees_in_file'],attendance=result['attendance_added'],merge_only=True,**result)
 except ValueError as exc:return jsonify(ok=False,error=str(exc)),400

@app.get('/api/master/export')
def master_export():
 dept=norm_dept(request.args.get('department',''))
 if not dept or dept=='ALL':return jsonify(ok=False,error='Specific department required'),400
 with db() as c:rows=[dict(x) for x in c.execute('SELECT employee_code,full_name,department,location_support,team_support,group_code,shift,active,updated_at FROM employees WHERE department=? ORDER BY active DESC,shift,location_support,employee_code',(dept,))]
 return jsonify(ok=True,version=2,department=dept,exported_at=bkk_now().isoformat(timespec='seconds'),employees=rows)

@app.post('/api/master/replace')
def master_replace():
 x=request.get_json(silent=True) or {}
 try:
  result=recovery.import_pack(x)
  return jsonify(ok=True,department=norm_dept(x.get('department')),total=result['employees_in_file'],active=result['employees_in_file'],attendance=result['attendance_added'],merge_only=True,**result)
 except ValueError as exc:return jsonify(ok=False,error=str(exc)),400

@app.get('/api/employees')
def employee_list():
 dept=norm_dept(request.args.get('department','')) or 'PE'
 with db() as c:
  if dept=='ALL':rows=[dict(x) for x in c.execute('SELECT * FROM employees ORDER BY active DESC,department,location_support,employee_code')]
  else:rows=[dict(x) for x in c.execute('SELECT * FROM employees WHERE department=? ORDER BY active DESC,location_support,employee_code',(dept,))]
 return jsonify(ok=True,department=dept,employees=rows)

@app.post('/api/employees')
def employee_save():
 x=request.get_json(force=True);emp=clean(x.get('employee_code')).upper();dept=norm_dept(x.get('department'))
 if not emp:return jsonify(ok=False,error='Employee No. required'),400
 if not dept or dept=='ALL':return jsonify(ok=False,error='Specific department required'),400
 ensure_department(dept);now=bkk_now().isoformat(timespec='microseconds')
 with db() as c:
  guard_department(c,emp,dept)
  c.execute('INSERT INTO employees(employee_code,full_name,department,position,active,updated_at,location_support,team_support,group_code,shift) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(employee_code) DO UPDATE SET full_name=excluded.full_name,department=excluded.department,active=excluded.active,updated_at=excluded.updated_at,location_support=excluded.location_support,team_support=excluded.team_support,group_code=excluded.group_code,shift=excluded.shift',(emp,clean(x.get('full_name')),dept,'',1 if x.get('active',True) else 0,now,clean(x.get('location_support')),clean(x.get('team_support')),clean(x.get('group_code')).upper(),clean(x.get('shift')).upper()))
 return jsonify(ok=True,department=dept)

@app.get('/api/auto-schedule')
def auto_schedule_get():
 dept=norm_dept(request.args.get('department',''))
 if not dept or dept=='ALL':return jsonify(ok=False,error='Specific department required'),400
 try:
  ensure_auto_schedule(dept)
  return jsonify(ok=True,store=store.kind,persistent=store.postgres,**schedules.diagnostics(dept))
 except ValueError as exc:return jsonify(ok=False,error=str(exc)),400

@app.post('/api/auto-schedule')
def auto_schedule_save_api():
 return jsonify(ok=False,error='Automatic schedules are managed by Make only'),409

@app.post('/api/auto-query/tick')
def auto_query_tick():
 if not auto_token_ok(request):return jsonify(ok=False,error='Auto Query token missing or invalid'),401
 return jsonify(ok=True,tasks=[],reason='make_only',timezone='Asia/Bangkok')

@app.post('/api/auto-query/complete')
def auto_query_complete():
 if not auto_token_ok(request):return jsonify(ok=False,error='Auto Query token missing or invalid'),401
 x=request.get_json(silent=True) or {};dept=norm_dept(x.get('department'))
 try:schedules.complete(dept,clean(x.get('slot_key')),clean(x.get('slot_date')),x.get('status'),clean(x.get('job_id')),clean(x.get('message')))
 except ValueError as exc:return jsonify(ok=False,error=str(exc)),409
 return jsonify(ok=True)

@app.post('/api/query')
def start():
 if QUERY_PAUSED:return jsonify(ok=False,error='พักการตรวจชั่วคราว • ดูผลเดิมได้'),409
 return enqueue_query(request.get_json(silent=True) or {})

def enqueue_query(x,fresh_after=None):
 dept=norm_dept(x.get('department'));now=bkk_now()
 if not dept or dept=='ALL':return jsonify(ok=False,error='Select one department before Query'),400
 source=clean(x.get('source')).upper() or 'MANUAL';task=None
 try:
  if source=='AUTO':
   return jsonify(ok=False,error='legacy_scheduler_disabled'),403
  else:
   source='MANUAL';v=resolve_view(x.get('mode'),now)
   if x.get('work_date') and x['work_date']!=v['work_date']:
    return jsonify(ok=False,error='The Thai date changed. Refresh the selected view before Query.'),409
  mode=v['mode'];wd=v['work_date'];query_shift=v['shift']
  history.capture_today()
  rows=history.roster(dept,wd,query_shift)
  if rows is None:return jsonify(ok=False,error='No saved roster for '+v['date_label']+'. Historical data is not inferred from the latest Excel.'),409
  missing_only=bool(x.get('missing_only',False))
  with lock:
   if QUERY_PAUSED:return jsonify(ok=False,error='Query paused'),409
   # Single process/thread-safe check + insert. Same full query covers missing-only too.
   for jid,existing in jobs.items():
    if existing.get('status') in ('queued','running') and (existing.get('department'),existing.get('work_date'),existing.get('query_shift'))==(dept,wd,query_shift):
     if fresh_after and (report_timestamp(existing.get('created_at')) or datetime.min.replace(tzinfo=BKK))<fresh_after:continue
     if not existing.get('missing_only') or existing.get('missing_only')==missing_only:
      if task:schedules.attach(dept,task['slot_key'],task['slot_date'],jid)
      return jsonify(ok=True,job_id=jid,duplicate=True,department=dept,status=existing['status'])
   j=uuid.uuid4().hex[:12]
   jobs[j]=dict(status='queued',total=len(rows),done=0,current='',message='Queued '+dept,
                department=dept,query_shift=query_shift,mode=mode,work_date=wd,missing_only=missing_only,
                source=source,trigger=clean(x.get('trigger')) or ('manual' if source=='MANUAL' else 'unknown'),
                created_at=now.isoformat(timespec='seconds'),scheduled_at=task['scheduled_at'] if task else '',
                started_at='',finished_at='',date_label=v['date_label'],timezone='Asia/Bangkok')
   history.save_job(j,jobs[j])
   if task:schedules.attach(dept,task['slot_key'],task['slot_date'],j)
  threading.Thread(target=runquery,args=(j,query_shift,wd,missing_only,dept),daemon=True).start()
  return jsonify(ok=True,job_id=j,department=dept,duplicate=False,status='queued',source=source,work_date=wd)
 except ValueError as exc:return jsonify(ok=False,error=str(exc)),400

@app.get('/api/query-status')
def query_status():
 dept=norm_dept(request.args.get('department',''))
 with lock:
  rows=[job_public(jid,j) for jid,j in jobs.items()]
 if dept and dept!='ALL':rows=[x for x in rows if x.get('department')==dept]
 def sortkey(x):return x.get('created_at') or x.get('started_at') or ''
 active=[x for x in rows if x.get('status') in ('queued','running')]
 active.sort(key=sortkey)
 recent=[x for x in rows if x.get('status') in ('done','error','cancelled')]
 recent.sort(key=lambda x:x.get('finished_at') or sortkey(x),reverse=True)
 for i,x in enumerate(active,1):x['queue_position']=i
 for x in active+recent:
  if x.get('scheduled_at') and x.get('started_at'):
   x['start_delay_minutes']=round(max(0,(datetime.fromisoformat(x['started_at'])-datetime.fromisoformat(x['scheduled_at'])).total_seconds()/60),1)
 with db() as c:
  row=c.execute("SELECT * FROM scheduler_contact WHERE id='last'").fetchone()
  contact=dict(row) if row else None
 running=next((x for x in active if x.get('status')=='running'),None)
 return jsonify(ok=True,server_time=bkk_now().isoformat(timespec='seconds'),timezone='Asia/Bangkok',views=[resolve_view(m,bkk_now()) for m in MODES],scheduler_contact=contact,query_paused=QUERY_PAUSED,query_busy=query_run_lock.locked(),running=running,active=active,queued=[x for x in active if x.get('status')=='queued'],recent=recent[:8])

@app.get('/api/job/<j>')
def job(j):
 with lock:x=jobs.get(j)
 return jsonify(ok=bool(x),**(x or {'error':'Job not found'}))

from data_recovery import Recovery
recovery=Recovery(store,ensure_auto_schedule)

@app.get('/api/data/export-all')
def export_all():
 return jsonify(recovery.export_all())

@app.post('/api/data/import-preview')
def import_preview():
 try:return jsonify(ok=True,**recovery.preview(request.get_json(silent=True) or {}))
 except ValueError as exc:return jsonify(ok=False,error=str(exc)),400

@app.post('/api/data/import')
def import_all():
 try:return jsonify(ok=True,**recovery.import_pack(request.get_json(silent=True) or {}))
 except ValueError as exc:return jsonify(ok=False,error=str(exc)),400

from master_sync import register_master_sync
master_sync=register_master_sync(app,store,query_run_lock)


# V12.2 report-only module: never starts or schedules an attendance query.
# The report roster and saved results both come from the V12 database.
LINE_REPORT_TOKEN=os.getenv('LINE_REPORT_TOKEN','').strip()

def line_report_auth():
 # Existing administrator token may preview only; automated sending requires a separate token.
 token=LINE_REPORT_TOKEN or (AUTO_QUERY_TOKEN if request.endpoint=='line_report_preview' else '')
 return len(token)>=24 and hmac.compare_digest(request.headers.get('X-Line-Report-Token',''),token)

def report_roster(conn):
 # Use the V12 master exclusively. No connection to V2.
 rows=[dict(r) for r in conn.execute("""SELECT e.employee_code AS employee_no,e.full_name,e.department,e.shift,e.updated_at
     FROM employees e JOIN departments d ON d.code=e.department
     WHERE e.active=1 AND d.active=1 ORDER BY e.department,e.employee_code""")]
 if not rows or any(r['shift'] not in ('D','N') or not r['employee_no'] or not r['department'] for r in rows):
  raise ValueError('empty_or_invalid_v12_roster')
 if len({r['employee_no'] for r in rows})!=len(rows):raise ValueError('duplicate_v12_roster')
 return rows

def report_timestamp(value):
 try:
  ts=datetime.fromisoformat(str(value).replace('Z','+00:00'))
 except (ValueError,TypeError):
  try:ts=datetime.strptime(str(value),'%d/%m/%Y %H:%M:%S')
  except (ValueError,TypeError):return None
 return ts.replace(tzinfo=BKK) if ts.tzinfo is None else ts.astimezone(BKK)

def saved_report_state(record,day,shift,now):
 if not record:return 'unknown',None
 queried=report_timestamp(record.get('query_at'))
 if not queried or queried.date()!=day or queried>now:return 'unknown',None
 status=record.get('status')
 cutoff=datetime.combine(day,dtime(8,30) if shift=='D' else dtime(20,30),BKK)
 if status=='PRESENT':
  scan=report_timestamp(record.get('scan_in'))
  if scan and scan.date()==day and scan<=queried and (scan.time()<dtime(12) if shift=='D' else scan.time()>=dtime(16)):
   return 'present',queried
 if status=='NO SCAN TODAY' and queried>=cutoff and not record.get('scan_in'):
  return 'no_scan',queried
 if status=='QUERY UNAVAILABLE':return 'error',queried
 return 'unknown',queried

@app.get('/line-report')
def line_report_page():
 # Same access as the existing V12 dashboard. No secret is embedded in the page.
 return """<!doctype html><html lang="th"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
 <title>V12.2.4 — LINE Report</title><style>body{font:16px system-ui;max-width:760px;margin:30px auto;padding:16px;color:#17212b}h2{margin-bottom:8px}a{color:#1463a3}label{display:block;margin:12px 0}select,button{font:inherit;padding:10px;margin:4px}button{cursor:pointer}button:disabled{opacity:.5}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f2f5f8;padding:16px;border-radius:10px}</style>
 <p><a href="/">← Attendance V12</a></p><h2>Attendance V12.2.4 — LINE Report</h2><p>อ่านผลตรวจที่บันทึกใน V12 ไม่สั่ง Query ใหม่ และไม่ต้องกรอก Token</p>
 <label>ช่วงเวลา <select id="view"><option value="DAY">Today (Day)</option><option value="TONIGHT">Tonight (Night)</option><option value="LAST_NIGHT">Last Night</option><option value="LAST_DAY">Last Day</option></select></label>
 <label><input type="checkbox" id="approved"> ยืนยันว่าได้รับอนุญาตให้นำข้อมูลที่บันทึกไว้มาใช้และรายงานภายใน</label>
 <button id="preview" onclick="run()">Preview Report</button> <button id="copy" onclick="copy()" disabled>Copy LINE Report</button>
 <p>ส่ง LINE ผ่าน Make โดยใช้ LINE Connection เดิม — <a href="https://www.make.com/en/login" target="_blank" rel="noopener">เปิด Make / Run once</a> สำหรับผู้ดูแล</p>
 <pre id="result" aria-live="polite">เลือกช่วงเวลาและกด Preview Report</pre>
 <script>
 let message='';
 const e=id=>document.getElementById(id);
 const states={PRESENT:'present','NO SCAN TODAY':'no_scan','QUERY UNAVAILABLE':'error'};
 const dateLabel=iso=>iso.split('-').reverse().join('/');
 const stamp=value=>{const d=new Date(value);return Number.isFinite(d.getTime())?new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Bangkok',day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(d):'ไม่มีข้อมูล'};
 async function run(){
  message='';e('copy').disabled=true;
  if(!e('approved').checked){e('result').textContent='ต้องยืนยันสิทธิ์ก่อน';return}
  e('preview').disabled=true;e('result').textContent='กำลังอ่านข้อมูลที่บันทึกไว้...';
  try{
   const view=e('view').value;
   const response=await fetch('/api/dashboard?department=ALL&view='+encodeURIComponent(view),{cache:'no-store'});
   if(!response.ok)throw new Error('Dashboard HTTP '+response.status);
   const data=await response.json();
   if(!data.ok || !Array.isArray(data.employees)||!data.view)throw new Error('ข้อมูล V12 ไม่พร้อม');
   const counts={present:0,no_scan:0,error:0,unknown:0}, missing={};let latest=0;
   const cutoff=Date.parse(data.view.work_date+'T'+(data.view.shift==='D'?'08:15':'20:15')+':00+07:00');
   for(const row of data.employees){
    const queried=Date.parse(row.query_at||'');
    let state=Number.isFinite(queried)?(states[row.status]||'unknown'):'unknown';
    if(state==='no_scan'&&(queried<cutoff||row.scan_in))state='unknown';
    if(state==='present'&&!row.scan_in)state='unknown';
    counts[state]++;
    if(Number.isFinite(queried))latest=Math.max(latest,queried);
    if(state==='no_scan'){
     const dept=String(row.department||'ไม่ระบุ');
     (missing[dept]??=[]).push(String(row.employee_code||'')+' - '+String(row.full_name||''));
    }
   }
   const ready=Date.parse(data.server_time)>=cutoff&&data.roster_known===true&&data.employees.length>0&&counts.error===0&&counts.unknown===0;
   const lines=[ready?'Attendance — ผู้ยังไม่สแกน':'⚠️ Attendance — ตรวจสอบข้อมูลไม่ครบ',
    'วันที่: '+dateLabel(data.view.work_date),'กะ: '+data.view.shift+' | ทุกแผนก',
    'Total HC: '+data.employees.length,'Present: '+counts.present,'No Scan: '+counts.no_scan,'Query Error: '+counts.error,'ตรวจไม่ครบ: '+counts.unknown,''];
   if(!ready)lines.push('ข้อมูลไม่ครบ ห้ามสรุปว่าไม่มาทำงาน');
   if(data.missing_rosters?.length)lines.push('ไม่พบทะเบียนของ: '+data.missing_rosters.join(', '));
   for(const dept of Object.keys(missing).sort()){lines.push('['+dept+'] — '+missing[dept].length+' คน',...missing[dept].sort().map(row=>'• '+row));}
   lines.push('','ข้อมูลล่าสุด Query เมื่อ : '+(latest?stamp(latest):'ไม่มีข้อมูล'),'รายงานจากผลตรวจที่บันทึกไว้ ไม่ใช่การตรวจสด');
   message=lines.join('\\n');e('result').textContent=message;e('copy').disabled=false;
  }catch(err){e('result').textContent='ไม่สามารถอ่านข้อมูล: '+err.message}
  finally{e('preview').disabled=false;}
 }
 async function copy(){if(!message)return;try{await navigator.clipboard.writeText(message);e('copy').textContent='Copied ✓';setTimeout(()=>e('copy').textContent='Copy LINE Report',1500)}catch(err){e('result').focus();alert('ไม่สามารถคัดลอกอัตโนมัติ กรุณาเลือกข้อความแล้ว Copy')}}
 for(const id of ['view','approved'])e(id).addEventListener('change',()=>{message='';e('copy').disabled=true;e('result').textContent='กด Preview Report เพื่อสร้างรายงานใหม่'});
 </script></html>"""

@app.get('/api/line-report/preview')
def line_report_preview():
 if not line_report_auth():return jsonify(ok=False,error='unauthorized_or_report_token_not_configured'),401
 if request.headers.get('X-Report-Approved')!='yes':return jsonify(ok=False,error='approval_required'),403
 shift=request.args.get('shift','').upper()
 if shift not in ('D','N'):return jsonify(ok=False,error='invalid_shift'),400
 now=bkk_now();day=now.date();wd=day.isoformat()
 counts={'present':0,'no_scan':0,'error':0,'unknown':0}
 missing={};query_times=[]
 try:
  with db() as conn:
   roster=report_roster(conn)
   current=[r for r in roster if r['shift']==shift]
   if not current:return jsonify(ok=False,error='empty_shift_roster',ready=False),409
   saved={}
   for dept in sorted({r['department'] for r in current}):
    for row in history.records(dept,wd,shift,conn) or []:
     saved[(dept,row['employee_code'])]=row
   for emp in current:
    row=saved.get((emp['department'],emp['employee_no']))
    # Reject saved results from an outdated employee assignment.
    if row and (row.get('shift')!=shift or row.get('department')!=emp['department'] or str(row.get('updated_at') or '')!=str(emp.get('updated_at') or '')):
     row=None
    state,queried=saved_report_state(row,day,shift,now)
    counts[state]+=1
    if queried:query_times.append(queried)
    if state=='no_scan':missing.setdefault(emp['department'],[]).append(emp)
 except Exception as exc:
  log('LINE report history unavailable: '+type(exc).__name__)
  return jsonify(ok=False,error='v12_roster_or_history_unavailable',ready=False),503
 ready=now>=datetime.combine(day,dtime(8,30) if shift=='D' else dtime(20,30),BKK) and counts['error']==0 and counts['unknown']==0
 lines=['🚨 Attendance — ผู้ยังไม่สแกน' if ready else '⚠️ Attendance — ตรวจสอบข้อมูลไม่ครบ',
        'วันที่: '+day.strftime('%d/%m/%Y'),'กะ: '+shift+' | ทุกแผนก',
        'Total HC: '+str(len(current)),'Present: '+str(counts['present']),
        'No Scan (ผลตรวจที่บันทึกไว้): '+str(counts['no_scan']),
        'Query Error: '+str(counts['error']),'ตรวจไม่ครบ: '+str(counts['unknown']),'']
 if not ready:lines.append('ข้อมูลไม่ครบ ห้ามตีความผู้ที่ไม่พบข้อมูลว่าไม่มาทำงาน')
 for dept,employees in sorted(missing.items()):
  lines.append('['+dept+'] — '+str(len(employees))+' คน')
  lines.extend('• '+str(e['employee_no'])+' - '+str(e['full_name'] or '') for e in employees)
 lines.append('')
 lines.append('ข้อมูลล่าสุด Query เมื่อ : '+(max(query_times).strftime('%d/%b/%Y %H:%M:%S') if query_times else 'ไม่มีข้อมูล'))
 lines.append('ทะเบียน V12 ล่าสุด ณ '+now.strftime('%d/%b/%Y %H:%M:%S'))
 lines.append('รายงานจากผลที่บันทึกไว้ ไม่ใช่การ Query สด')
 return jsonify(ok=True,ready=ready,work_date=wd,shift=shift,total=len(current),counts=counts,
                roster_total=len(roster),roster_source='v12',
                source='saved_history',line_message='\n'.join(lines),line_sent=False,source_requested=False)


def line_report_automation_allowed():
 return False  # LINE delivery uses the Make webhook only

@app.post('/api/line-report/claim')
def line_report_claim():
 """Make may claim a complete saved report once per date and shift.
 No query, LINE call, or automatic activation is performed here.
 """
 if not line_report_auth():return jsonify(ok=False,error='unauthorized'),401
 if not line_report_automation_allowed():return jsonify(ok=False,error='report_automation_disabled'),403
 if request.headers.get('X-Report-Approved')!='yes':return jsonify(ok=False,error='approval_required'),403
 response=line_report_preview()
 if isinstance(response,tuple):return response
 payload=response.get_json()
 if not payload.get('ready'):return jsonify(ok=True,claimed=False,ready=False,reason='saved_results_incomplete_or_before_cutoff')
 claim_id=uuid.uuid4().hex
 with db() as conn:
  conn.write_lock()
  conn.execute("""CREATE TABLE IF NOT EXISTS line_report_claims(
                  work_date TEXT NOT NULL,shift TEXT NOT NULL,claim_id TEXT NOT NULL,
                  state TEXT NOT NULL,claimed_at TEXT NOT NULL,acknowledged_at TEXT,
                  PRIMARY KEY(work_date,shift))""")
  existing=conn.execute('SELECT state FROM line_report_claims WHERE work_date=? AND shift=?',(payload['work_date'],payload['shift'])).fetchone()
  if existing:return jsonify(ok=True,claimed=False,ready=True,reason='already_claimed',state=existing['state'])
  conn.execute('INSERT INTO line_report_claims(work_date,shift,claim_id,state,claimed_at) VALUES(?,?,?,?,?)',
               (payload['work_date'],payload['shift'],claim_id,'claimed',bkk_now().isoformat(timespec='seconds')))
 return jsonify(ok=True,claimed=True,ready=True,claim_id=claim_id,work_date=payload['work_date'],
                shift=payload['shift'],line_message=payload['line_message'])

@app.post('/api/line-report/ack')
def line_report_ack():
 """Record only an acknowledged LINE response; never re-open a claim."""
 if not line_report_auth():return jsonify(ok=False,error='unauthorized'),401
 if not line_report_automation_allowed():return jsonify(ok=False,error='report_automation_disabled'),403
 x=request.get_json(silent=True) or {}
 claim_id=clean(x.get('claim_id'))
 if not re.fullmatch('[a-f0-9]{32}',claim_id) or x.get('line_success') is not True:return jsonify(ok=False,error='invalid_ack'),400
 with db() as conn:
  conn.write_lock()
  row=conn.execute('SELECT state FROM line_report_claims WHERE claim_id=?',(claim_id,)).fetchone()
  if not row:return jsonify(ok=False,error='claim_not_found'),404
  if row['state']!='sent':
   conn.execute("UPDATE line_report_claims SET state='sent',acknowledged_at=? WHERE claim_id=?",(bkk_now().isoformat(timespec='seconds'),claim_id))
 return jsonify(ok=True,state='sent')


# Direct LINE delivery: server-to-server only using the existing Auto Query secret.
# A separate workflow calls this endpoint; the original V12 Query workflow is unchanged.
REPORT_SLOTS={'day1':('D',dtime(8,15),0),'day2':('D',dtime(18,0),0),
              'night1':('N',dtime(20,15),0),'night_final':('N',dtime(6,0),-1)}

def delivery_slot(now,requested='auto'):
 candidates=[]
 for key,(shift,clock,offset) in REPORT_SLOTS.items():
  if requested not in ('auto',key):continue
  due=datetime.combine(now.date(),clock,BKK)
  if due<=now<due+timedelta(hours=3):
   candidates.append((due,key,shift,(due.date()+timedelta(days=offset)).isoformat()))
 return max(candidates) if candidates else None

def delivery_payload(due,key,shift,wd,now):
 counts={'present':0,'no_scan':0,'error':0,'unknown':0};missing={};times=[]
 with db() as conn:
  departments=[r['code'] for r in conn.execute('SELECT code FROM departments WHERE active=1 ORDER BY code')]
  roster=[]
  if wd==now.date().isoformat():
   master=report_roster(conn)
   roster=[{**r,'employee_code':r['employee_no']} for r in master if r['shift']==shift]
  else:
   # Historical night final must use the recorded roster, not today's assignments.
   for dept in departments:
    saved_roster=history.roster(dept,wd,shift,conn)
    if saved_roster is None:return {'ready':False,'reason':'missing_historical_roster'}
    roster.extend(saved_roster)
  if not roster or len({r['employee_code'] for r in roster})!=len(roster):
   return {'ready':False,'reason':'empty_or_duplicate_roster'}
  saved={}
  for dept in sorted({r['department'] for r in roster}):
   for r in history.records(dept,wd,shift,conn) or []:saved[(dept,r['employee_code'])]=r
  for e in roster:
   row=saved.get((e['department'],e['employee_code']))
   state='unknown'
   if row and row.get('shift')==shift and str(row.get('updated_at') or '')==str(e.get('updated_at') or ''):
    queried=report_timestamp(row.get('query_at'))
    if queried and due<=queried<=now:
     times.append(queried)
     status=row.get('status')
     if status=='PRESENT' and row.get('scan_in'):state='present'
     elif status=='NO SCAN TODAY' and not row.get('scan_in'):state='no_scan'
     elif status=='QUERY UNAVAILABLE':state='error'
   counts[state]+=1
   if state=='no_scan':missing.setdefault(e['department'],[]).append(e)
 ready=counts['unknown']==0 and counts['present']+counts['no_scan']>0
 result={'ready':ready,'counts':counts,'total':len(roster),'work_date':wd,'shift':shift,'slot':key}
 if not ready:return result
 lines=['Attendance — ผู้ยังไม่สแกน','วันที่: '+date.fromisoformat(wd).strftime('%d/%m/%Y'),
        'กะ: '+shift+' | '+key+' | ทุกแผนก','Total HC: '+str(len(roster)),
        'Present: '+str(counts['present']),'No Scan: '+str(counts['no_scan']),'Query Error: '+str(counts['error']),'']
 for dept,people in sorted(missing.items()):
  lines.append('['+dept+'] — '+str(len(people))+' คน')
  lines.extend('• '+str(e['employee_code'])+' - '+str(e['full_name'] or '') for e in sorted(people,key=lambda p:p['employee_code']))
 lines.extend(['','ข้อมูลล่าสุด Query เมื่อ : '+max(times).strftime('%d/%b/%Y %H:%M:%S')])
 result['line_message']='\n'.join(lines)
 import hashlib
 result['snapshot']=hashlib.sha256(json.dumps([wd,shift,counts,missing,sorted(t.isoformat() for t in times)],sort_keys=True,default=str).encode()).hexdigest()
 return result

@app.post('/api/line-report/deliver')
def line_report_deliver():
 # Never allow anonymous website visitors to send LINE. GitHub Actions reuses the V12 machine token.
 if not auto_token_ok(request):return jsonify(ok=False,error='unauthorized'),401
 if not line_report_automation_allowed():return jsonify(ok=True,sent=False,reason='disabled')
 token=os.environ.get('LINE_CHANNEL_ACCESS_TOKEN','').strip()
 target=os.environ.get('LINE_TARGET_ID','').strip()
 if not token or not re.fullmatch(r'[UCR][0-9a-fA-F]{32}',target):
  return jsonify(ok=True,sent=False,reason='line_credentials_not_configured')
 x=request.get_json(silent=True) or {};requested=clean(x.get('slot')) or 'auto'
 if requested not in ('auto',*REPORT_SLOTS):return jsonify(ok=False,error='invalid_slot'),400
 now=bkk_now();selected=delivery_slot(now,requested)
 if not selected:return jsonify(ok=True,sent=False,reason='outside_slot_window')
 due,key,shift,wd=selected
 try:payload=delivery_payload(due,key,shift,wd,now)
 except Exception as exc:
  log('LINE delivery report unavailable '+type(exc).__name__)
  return jsonify(ok=False,error='report_unavailable'),503
 if not payload['ready']:return jsonify(ok=True,sent=False,reason='saved_results_incomplete',**payload)
 msg=payload['line_message']
 if len(msg.encode('utf-16-le'))//2>5000:return jsonify(ok=False,error='line_message_too_long'),409
 # Persist an immutable, unique claim before network I/O. Never automatically reopen uncertain delivery.
 with db() as conn:
  conn.write_lock()
  conn.execute("""CREATE TABLE IF NOT EXISTS line_delivery_slots(
     work_date TEXT NOT NULL,slot TEXT NOT NULL,state TEXT NOT NULL,
     retry_key TEXT NOT NULL,claimed_at TEXT NOT NULL,finished_at TEXT,
     PRIMARY KEY(work_date,slot))""")
  existing=conn.execute('SELECT state FROM line_delivery_slots WHERE work_date=? AND slot=?',(wd,key)).fetchone()
  if existing:return jsonify(ok=True,sent=False,reason='already_claimed',state=existing['state'],slot=key)
  retry_key=str(uuid.uuid4())
  conn.execute('INSERT INTO line_delivery_slots(work_date,slot,state,retry_key,claimed_at) VALUES(?,?,?,?,?)',
    (wd,key,'claimed',retry_key,now.isoformat(timespec='seconds')))
 import urllib.request,urllib.error
 body=json.dumps({'to':target,'messages':[{'type':'text','text':msg}]},ensure_ascii=False).encode('utf-8')
 req=urllib.request.Request('https://api.line.me/v2/bot/message/push',data=body,method='POST',
      headers={'Authorization':'Bearer '+token,'Content-Type':'application/json','X-Line-Retry-Key':retry_key})
 state='uncertain';status=None
 try:
  with urllib.request.urlopen(req,timeout=20) as response:status=response.status
  if status==200:state='sent'
 except urllib.error.HTTPError as exc:
  status=exc.code
  if status==409 and exc.headers.get('x-line-accepted-request-id'):state='sent'
  elif 400<=status<500:state='rejected'
 except Exception as exc:log('LINE delivery uncertainty '+type(exc).__name__)
 with db() as conn:
  conn.execute('UPDATE line_delivery_slots SET state=?,finished_at=? WHERE work_date=? AND slot=?',
               (state,bkk_now().isoformat(timespec='seconds'),wd,key))
 log('LINE delivery slot='+key+' state='+state+' HTTP='+str(status))
 return jsonify(ok=state=='sent',sent=state=='sent',state=state,slot=key,work_date=wd,http_status=status)

# Make reads one completed report per time slot and sends using its existing LINE connection.
# Only a separate server-side report secret may claim/ack. No browser token or LINE secret is needed.
def make_report_auth():
 token=os.getenv('LINE_REPORT_TOKEN','').strip()
 return len(token)>=24 and hmac.compare_digest(request.headers.get('X-Line-Report-Token',''),token)

def make_report_enabled():
 return os.getenv('LINE_REPORT_MAKE_ENABLED','0')=='1'

def make_notify(wd,shift,jid):
 # Never pass a roster, credentials or LINE message to the trigger.
 url=os.getenv('MAKE_BATCH_WEBHOOK_URL','').strip()
 if not url or not make_report_enabled():return
 if not re.fullmatch(r'https://hook\.(?:us|eu)[0-9]+\.make\.com/[A-Za-z0-9_-]{16,128}',url):
  log('Make hook invalid URL');return
 try:
  with db() as c:
   c.write_lock()
   batch_table(c)
   data,states=batch_info(c,wd,shift)
   event=data.get('event_id')
   if not event or jid not in data['ids'] or data.get('notified'):return
   if not states or any(s.get('status')!='done' for s in states):return
   data['notified']=True
   c.execute('UPDATE make_shift_batches SET job_ids=? WHERE work_date=? AND shift=?',(json.dumps(data),wd,shift))
  threading.Thread(target=post_make_event,args=(url,event),daemon=True).start()
 except Exception as exc:log('Make hook check failed '+type(exc).__name__)

def post_make_event(url,event):
 import urllib.request,urllib.error
 class NoRedirect(urllib.request.HTTPRedirectHandler):
  def redirect_request(self,*args):return None
 req=urllib.request.Request(url,data=json.dumps({'event_id':event}).encode(),headers={'Content-Type':'application/json'},method='POST')
 for delay in (0,10,45):
  if delay:time.sleep(delay)
  try:
   with urllib.request.build_opener(NoRedirect()).open(req,timeout=12) as resp:
    if 200<=resp.status<300:
     log('Make batch webhook accepted');return True
  except urllib.error.HTTPError as exc:
   if exc.code<500 and exc.code not in (408,429):break
  except Exception:pass
 log('Make batch webhook failed')

def manual_table(c):
 c.execute("""CREATE TABLE IF NOT EXISTS manual_line_events(
 event_id TEXT PRIMARY KEY, snapshot TEXT UNIQUE NOT NULL, mode TEXT NOT NULL,
 created TEXT NOT NULL, state TEXT NOT NULL)""")

def manual_payload(mode):
 now=bkk_now()
 v=resolve_view(mode,now)
 wd,shift=v['work_date'],v['shift']
 with lock:
  if any(j.get('status') in ('running','queued') and j.get('work_date')==wd and j.get('query_shift')==shift for j in jobs.values()):
   return {'ready':False,'reason':'busy'}
 start=datetime.combine(date.fromisoformat(wd),dtime(0),BKK)
 return delivery_payload(start,'Day' if shift=='D' else 'Night',shift,wd,now)

@app.post('/api/line-report/manual')
def manual_line():
 from itsdangerous import URLSafeTimedSerializer,BadSignature
 if request.headers.get('X-V12-Manual')!='1' or not request.is_json:return jsonify(error='invalid_request'),400
 if not make_report_enabled() or len(LINE_REPORT_TOKEN)<24:return jsonify(error='disabled'),403
 signer=URLSafeTimedSerializer(LINE_REPORT_TOKEN,salt='manual-line-v1')
 try:allowed=signer.loads(request.cookies.get('v12_sender',''),max_age=31536000)=='sender'
 except BadSignature:allowed=False
 device_action=(request.get_json() or {}).get('action')
 if device_action in ('remember','forget'):
  res=jsonify(remembered=allowed and device_action=='remember')
  res.headers['Cache-Control']='no-store'
  if device_action=='forget':
   res.delete_cookie('v12_sender',path='/api/line-report/manual',secure=True,httponly=True,samesite='Strict')
  elif allowed:
   res.set_cookie('v12_sender',signer.dumps('sender'),max_age=31536000,secure=True,httponly=True,samesite='Strict',path='/api/line-report/manual')
  return res
 if not allowed:
  if not make_report_auth():return jsonify(error='auth'),401
  res=jsonify(authorized=True)
  res.set_cookie('v12_sender',signer.dumps('sender'),max_age=31536000,secure=True,httponly=True,samesite='Strict',path='/api/line-report/manual')
  return res
 x=request.get_json() or {}
 action=x.get('action')
 if action=='status':
  with db() as c:
   row=c.execute('SELECT state FROM line_delivery_slots WHERE retry_key=?',(clean(x.get('claim_id')),)).fetchone()
  return jsonify(state=row[0] if row else 'unknown')
 mode=x.get('mode')
 if mode not in MODES or action not in ('preview','send'):return jsonify(error='invalid_request'),400
 p=manual_payload(mode)
 if not p.get('ready'):return jsonify(p)
 if len(p['line_message'].encode('utf-16-le'))//2>5000:return jsonify(error='too_long'),409
 if action=='preview':return jsonify(p)
 if x.get('snapshot')!=p['snapshot']:return jsonify(error='changed'),409
 url=os.getenv('MAKE_BATCH_WEBHOOK_URL','').strip()
 if not re.fullmatch(r'https://hook\.(?:us|eu)[0-9]+\.make\.com/[A-Za-z0-9_-]{16,128}',url):return jsonify(error='no_hook'),409
 event=uuid.uuid4()
 claim=str(event)
 with db() as c:
  c.write_lock()
  manual_table(c)
  ensure_line_slots(c)
  old=c.execute('SELECT event_id,state FROM manual_line_events WHERE snapshot=?',(p['snapshot'],)).fetchone()
  if old and old[1] not in ('failed','changed'):
   return jsonify(error='duplicate',claim_id=str(uuid.UUID(old[0]))),409
  if old:c.execute('DELETE FROM manual_line_events WHERE snapshot=?',(p['snapshot'],))
  c.execute('INSERT INTO manual_line_events VALUES(?,?,?,?,?)',(event.hex,p['snapshot'],mode,bkk_now().isoformat(),'pending'))
  c.execute('INSERT INTO line_delivery_slots(work_date,slot,state,retry_key,claimed_at) VALUES(?,?,?,?,?)',(p['work_date'],'manual:'+event.hex,'pending',claim,bkk_now().isoformat()))
 threading.Thread(target=manual_notify,args=(url,event.hex),daemon=True).start()
 return jsonify(state='pending',claim_id=claim)

def ensure_line_slots(c):
 c.execute("""CREATE TABLE IF NOT EXISTS line_delivery_slots(
 work_date TEXT NOT NULL,slot TEXT NOT NULL,state TEXT NOT NULL,
 retry_key TEXT NOT NULL,claimed_at TEXT NOT NULL,finished_at TEXT,
 PRIMARY KEY(work_date,slot))""")

def manual_state(c,event,state):
 c.execute('UPDATE manual_line_events SET state=? WHERE event_id=? AND state=?',(state,event,'pending'))
 c.execute('UPDATE line_delivery_slots SET state=? WHERE retry_key=? AND state=?',(state,str(uuid.UUID(event)),'pending'))

def manual_notify(url,event):
 if not post_make_event(url,event):
  with db() as c:
   c.write_lock()
   manual_state(c,event,'failed')

def manual_claim(event):
 with db() as c:
  manual_table(c)
  row=c.execute('SELECT snapshot,mode,created,state FROM manual_line_events WHERE event_id=?',(event,)).fetchone()
 if not row:return None
 if row[3]!='pending':return jsonify(ok=True,ready=False,claimed=False,reason='duplicate')
 p=manual_payload(row[1])
 with db() as c:
  c.write_lock()
  if c.execute('SELECT count(*) FROM manual_line_events WHERE event_id=? AND state=?',(event,'pending')).fetchone()[0]!=1:
   return jsonify(ok=True,ready=False,claimed=False,reason='duplicate')
  if p.get('snapshot')!=row[0] or bkk_now()-report_timestamp(row[2])>timedelta(minutes=10):
   manual_state(c,event,'changed')
   return jsonify(ok=True,ready=False,claimed=False,reason='changed')
  manual_state(c,event,'make_claimed')
 return jsonify(ok=True,claimed=True,claim_id=str(uuid.UUID(event)),**p)

def make_shift_window(now):
 day=8<=now.hour<20
 work=now.date()-timedelta(days=int(now.hour<8))
 return (datetime.combine(work,dtime(8 if day else 20),BKK),
         'day1' if day else 'night1','D' if day else 'N',work.isoformat(),
         'DAY' if day else 'LAST_NIGHT' if now.hour<8 else 'TONIGHT')

def batch_table(c):
 c.execute('CREATE TABLE IF NOT EXISTS make_shift_batches(work_date TEXT,shift TEXT,job_ids TEXT NOT NULL,PRIMARY KEY(work_date,shift))')

def batch_info(c,wd,shift):
 row=c.execute('SELECT job_ids FROM make_shift_batches WHERE work_date=? AND shift=?',(wd,shift)).fetchone()
 if not row:return {},[]
 data=json.loads(row[0])
 if isinstance(data,list):data={'ids':data}
 states=[]
 for jid in data.get('ids',[]):
  saved=c.execute('SELECT payload_json FROM query_journal WHERE job_id=?',(jid,)).fetchone()
  states.append(json.loads(saved[0]) if saved else {})
 return data,states

@app.post('/api/line-report/make/query')
def make_shift_query():
 if not auto_token_ok(request):return jsonify(ok=False,error='unauthorized'),401
 if QUERY_PAUSED:return jsonify(ok=True,started=False,reason='query_paused')
 if not make_report_enabled():return jsonify(ok=False,error='make_delivery_disabled'),403
 now=bkk_now().replace(microsecond=0)
 due,key,shift,wd,mode=make_shift_window(now)
 with db() as c:
  c.write_lock()
  batch_table(c)
  data,states=batch_info(c,wd,shift)
  stamp=report_timestamp(data.get('since'))
  if (stamp and now-stamp<timedelta(seconds=60)) or any(j.get('status') in ('queued','running') for j in states):
   return jsonify(ok=True,started=False,reason='already_started',work_date=wd,shift=shift)
  if mode=='LAST_NIGHT':
   depts=[]
   for r in c.execute('SELECT code FROM departments WHERE active=1 ORDER BY code').fetchall():
    rows=history.roster(r['code'],wd,shift,c)
    if rows is None:return jsonify(ok=False,error='missing_historical_roster'),409
    if rows:depts.append(r['code'])
  else:
   depts=sorted({r['department'] for r in report_roster(c) if r['shift']==shift})
  if not depts:return jsonify(ok=False,error='empty_roster'),409
  pending=json.dumps(dict(since=now.isoformat(),ids=[]))
  c.execute('INSERT INTO make_shift_batches(work_date,shift,job_ids) VALUES(?,?,?) ON CONFLICT(work_date,shift) DO UPDATE SET job_ids=excluded.job_ids',(wd,shift,pending))
 ids=[]
 for dept in depts:
  response=app.make_response(enqueue_query(dict(department=dept,work_date=wd,mode=mode,trigger='MAKE_SHIFT'),fresh_after=now))
  if QUERY_PAUSED:return jsonify(ok=True,started=False,reason='query_paused')
  if response.status_code!=200:return jsonify(ok=False,error='queue_failed',department=dept),503
  ids.append(response.get_json()['job_id'])
 with db() as c:
  c.execute('UPDATE make_shift_batches SET job_ids=? WHERE work_date=? AND shift=? AND job_ids=?',(json.dumps(dict(since=now.isoformat(),ids=ids,event_id=uuid.uuid4().hex)),wd,shift,pending))
 make_notify(wd,shift,ids[-1])
 return jsonify(ok=True,started=True,department_count=len(ids),work_date=wd,shift=shift)

def ready_batches(now,event_id=None):
 result=[]
 with db() as c:
  batch_table(c)
  current=make_shift_window(now)
  for floor,key,shift,wd,mode in (current,make_shift_window(current[0]-timedelta(seconds=1))):
   data,states=batch_info(c,wd,shift)
   if event_id and data.get("event_id")!=event_id:continue
   if not states or not all(j.get('status')=='done' for j in states):continue
   since=report_timestamp(data.get('since') or states[0].get('created_at'))
   if since and floor<=since<=now<since+timedelta(hours=3):
    result.append((since,key,shift,wd))
 return result

@app.post('/api/line-report/make/claim')
def make_report_claim():
 if not make_report_auth():return jsonify(ok=False,error='unauthorized'),401
 if not make_report_enabled():return jsonify(ok=False,error='make_delivery_disabled'),403
 x=request.get_json(silent=True) or {}
 selected_slot=clean(x.get('slot')) or 'auto'
 if selected_slot=='batch':
  event_id=x.get('event_id')
  if 'event_id' in x and (not isinstance(event_id,str) or not re.fullmatch('[0-9a-f]{32}',event_id)):
   return jsonify(ok=True,ready=False,claimed=False,reason='invalid_event')
  if event_id:
   manual=manual_claim(event_id)
   if manual is not None:return manual
  batches=ready_batches(bkk_now(),event_id)
  if not batches:
   return jsonify(ok=True,claimed=False,ready=False,reason='waiting_for_batch')
 elif selected_slot not in ('auto',*REPORT_SLOTS):return jsonify(ok=False,error='invalid_slot'),400
 now=bkk_now()
 # Automatic Make runs consider all currently due windows, oldest first; at most one report per run.
 candidates=[]
 for key in REPORT_SLOTS:
  if selected_slot not in ('auto',key):continue
  selected=delivery_slot(now,key)
  if selected:candidates.append(selected)
 if selected_slot=='batch':candidates=batches
 if not candidates:return jsonify(ok=True,claimed=False,ready=False,reason='outside_slot_window')
 for due,key,shift,wd in sorted(candidates):
  try:payload=delivery_payload(due,key,shift,wd,now)
  except Exception as exc:
   log('Make report unavailable '+type(exc).__name__)
   return jsonify(ok=False,error='report_unavailable'),503
  if not payload.get('ready'):
   if selected_slot=='batch':
    reason=payload.get('reason') or 'incomplete_batch_results'
    counts=payload.get('counts',{})
    log('Make batch blocked '+reason+' counts='+json.dumps(counts))
    return jsonify(ok=True,claimed=False,ready=False,reason=reason,counts=counts)
   continue
  message=payload['line_message']
  if len(message.encode('utf-16-le'))//2>5000:return jsonify(ok=False,error='line_message_too_long'),409
  # Share the slot ledger with direct delivery so both mechanisms cannot duplicate a report.
  with db() as conn:
   conn.write_lock()
   conn.execute("""CREATE TABLE IF NOT EXISTS line_delivery_slots(
      work_date TEXT NOT NULL,slot TEXT NOT NULL,state TEXT NOT NULL,
      retry_key TEXT NOT NULL,claimed_at TEXT NOT NULL,finished_at TEXT,
      PRIMARY KEY(work_date,slot))""")
   ledger_key=key
   existing=conn.execute('SELECT state,claimed_at FROM line_delivery_slots WHERE work_date=? AND slot=?',(wd,key)).fetchone()
   if selected_slot=='batch':
    latest,states=batch_info(conn,wd,shift)
    if event_id and latest.get('event_id')!=event_id:return jsonify(ok=True,ready=False,claimed=False,reason='batch_changed')
    if not states or not all(j.get('status')=='done' for j in states) or report_timestamp(latest.get('since') or states[0].get('created_at'))!=due:
     return jsonify(ok=True,claimed=False,ready=False,reason='batch_changed')
    # Keep the first claim shared with legacy delivery. A later, distinct run
    # gets a unique ledger entry without deleting history or resetting ACKs.
    if existing:
     previous=report_timestamp(existing['claimed_at'])
     if previous and previous<due:
      ledger_key=key+':batch:'+due.isoformat()
      existing=conn.execute('SELECT state FROM line_delivery_slots WHERE work_date=? AND slot=?',(wd,ledger_key)).fetchone()
    if existing:
     reason='batch_already_sent' if existing['state'] in ('sent','make_sent') else 'batch_already_claimed'
     log('Make batch blocked '+reason+' shift='+shift+' since='+due.isoformat())
     return jsonify(ok=True,claimed=False,ready=False,reason=reason)
   elif existing:continue
   claim_id=str(uuid.uuid4())
   manual_table(conn)
   prior=conn.execute('SELECT state FROM manual_line_events WHERE snapshot=?',(payload['snapshot'],)).fetchone()
   if prior and prior[0] not in ('failed','changed'):return jsonify(ok=True,ready=False,claimed=False,reason='duplicate_snapshot')
   if prior:conn.execute('DELETE FROM manual_line_events WHERE snapshot=?',(payload['snapshot'],))
   conn.execute('INSERT INTO manual_line_events VALUES(?,?,?,?,?)',(uuid.UUID(claim_id).hex,payload['snapshot'],'AUTO',now.isoformat(),'make_claimed'))
   conn.execute('INSERT INTO line_delivery_slots(work_date,slot,state,retry_key,claimed_at) VALUES(?,?,?,?,?)',
      (wd,ledger_key,'make_claimed',claim_id,now.isoformat(timespec='seconds')))
  # Do not log employees or report content.
  log('Make report claimed slot='+key+' work_date='+wd)
  return jsonify(ok=True,claimed=True,ready=True,claim_id=claim_id,work_date=wd,shift=shift,slot=key,
                 line_message=message,counts=payload['counts'],total=payload['total'])
 return jsonify(ok=True,claimed=False,ready=False,reason='saved_results_incomplete_or_already_claimed')

@app.post('/api/line-report/make/ack')
def make_report_ack():
 if not make_report_auth():return jsonify(ok=False,error='unauthorized'),401
 if not make_report_enabled():return jsonify(ok=False,error='make_delivery_disabled'),403
 x=request.get_json(silent=True) or {};claim_id=clean(x.get('claim_id'))
 try:claim_id=str(uuid.UUID(claim_id))
 except (ValueError,AttributeError):return jsonify(ok=False,error='invalid_claim_id'),400
 if x.get('line_success') is not True:return jsonify(ok=False,error='LINE_success_required'),400
 with db() as conn:
  conn.write_lock()
  conn.execute("""CREATE TABLE IF NOT EXISTS line_delivery_slots(
     work_date TEXT NOT NULL,slot TEXT NOT NULL,state TEXT NOT NULL,
     retry_key TEXT NOT NULL,claimed_at TEXT NOT NULL,finished_at TEXT,
     PRIMARY KEY(work_date,slot))""")
  row=conn.execute('SELECT state FROM line_delivery_slots WHERE retry_key=?',(claim_id,)).fetchone()
  if not row or row['state'] not in ('make_claimed','make_sent'):
   return jsonify(ok=False,error='claim_not_found'),404
  if row['state']=='make_claimed':
   conn.execute("UPDATE line_delivery_slots SET state='make_sent',finished_at=? WHERE retry_key=?",
                (bkk_now().isoformat(timespec='seconds'),claim_id))
 return jsonify(ok=True,state='make_sent')

def line_report_startup_check():
 # Read-only health check; aggregate counts only.
 try:
  with db() as conn:
   roster=report_roster(conn)
  log('LINE_REPORT_READY v12_roster='+str(len(roster))+
      ' day='+str(sum(r['shift']=='D' for r in roster))+
      ' night='+str(sum(r['shift']=='N' for r in roster))+
      ' preview_auth='+str(len(LINE_REPORT_TOKEN or AUTO_QUERY_TOKEN)>=24)+
      ' automation='+str(line_report_automation_allowed()))
 except Exception as exc:
  log('LINE_REPORT_NOT_READY '+type(exc).__name__)

# Do not prevent the existing web application from starting if the report check fails.
threading.Thread(target=line_report_startup_check,daemon=True).start()

if __name__=='__main__':app.run(host='0.0.0.0',port=int(os.getenv('PORT','5000')),debug=False,threaded=True)
