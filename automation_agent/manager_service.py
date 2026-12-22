"""Thin integration layer. Dashboard handlers never execute Windows UI calls."""
import json,re,threading,time
from pathlib import Path
from .agent_client import AgentClient
from .queue_bridge import QueueBridge
from .workflows import workflow

AUTO_RETRY_MAX=2     # automatic retries of one workflow after a passing failure; then the user decides
AUTO_RETRY_AFTER=120  # seconds to wait first (a tab reloads, Studio or ChatGPT recovers)

class AutomationService:
 def __init__(self,home,queue_getter):
  self.home=Path(home);self.queue_getter=queue_getter;self.client=AgentClient(self.home);self.client.start_supervisor();self.bridge=None;self.wincontrol_lock=threading.Lock();self.auto_retries=self.load_auto_retries()
 def ensure_bridge(self):
  if self.bridge is None:self.bridge=QueueBridge(self.queue_getter(),self.client)
 def reset_bridge(self):
  if self.bridge:self.bridge.close();self.bridge=None
 def snapshot(self):
  s=self.client.snapshot()
  # A queue round that failed (database full, checkpoint not writable) is shown next to the Agent's own storage error.
  return dict(s,bridge_error=self.bridge.error) if self.bridge and self.bridge.error else s
 def control(self,data):
  cmd=data.get('command')
  if cmd=='wincontrol_cancel':
   task_id=str(data.get('task_id') or '')
   agent=self.client.request('/state',timeout=7)
   task=next((t for t in agent.get('tasks',[]) if t.get('id')==task_id),None)
   if not task or task.get('current_stage')!='WinControl' or not task.get('context',{}).get('wincontrol_task'):raise ValueError('Chỉ hủy được task WinControl đang được giao diện này theo dõi')
   return self.client.request('/cancel',{'task_id':task_id},timeout=7)
  if cmd=='wincontrol':
   with self.wincontrol_lock:
    text=str(data.get('text') or '').strip()
    request_id=str(data.get('request_id') or '')[:80]
    if not text:raise ValueError('Nhập lệnh WinControl')
    if len(text)>4000:raise ValueError('Lệnh WinControl quá dài (tối đa 4000 ký tự)')
    if not self.snapshot().get('online'):raise ValueError('Windows Agent chưa kết nối')
    agent=self.client.request('/state',timeout=7)
    # The same send (double click, browser retry) returns the task it already created instead of a second one.
    same=next((t for t in agent.get('tasks',[]) if request_id and t.get('context',{}).get('wincontrol_request_id')==request_id),None)
    if same:return {'intent':'WINCONTROL_CHATGPT_LOOP','summary':'Lệnh này đã được nhận trước đó; không gửi lại.','task_id':same['id'],'duplicate':True}
    # WinControl has its own Agent lane: production may keep running; only a second WinControl task is refused.
    active=[t for t in agent.get('tasks',[]) if t.get('status') in ('running','waiting') and (t.get('context') or {}).get('wincontrol_task')]
    if agent.get('wincontrol_task') or active:raise ValueError('WinControl đang có nhiệm vụ chạy; chờ xong hoặc dừng nhiệm vụ đó')
    settings={}
    try:settings=json.loads((self.home/'settings.json').read_text(encoding='utf8'))
    except (OSError,ValueError):pass
    page_url=(settings.get('chrome_mcp') or {}).get('page_url')
    if not page_url:raise ValueError('CHROME_MCP_NOT_CONFIGURED')
    q=self.queue_getter();projects=[{k:p.get(k) for k in ('id','name','status','current_stage')} for p in q.list()][:15]
    tasks=[{k:(str(t.get(k))[:160] if k=='error' and t.get(k) else t.get(k)) for k in ('id','status','current_stage','current_action','error')} for t in agent.get('tasks',[]) if t.get('status') in ('running','waiting','paused','failed','timeout','needs_review')][-8:]
    live={'agent':{k:agent.get(k) for k in ('online','enabled','pid','current_task','error')},'projects':projects,'tasks':tasks}
    from .wincontrol_chat_loop import initial_prompt
    task_id=__import__('uuid').uuid4().hex
    exchange='wincontrol-'+task_id+'-initial'
    context={'target_app':'chrome','expected_url':page_url,'wincontrol_task':True,'wincontrol_command':text,'wincontrol_request_id':request_id or task_id,'wincontrol_round':0,'wincontrol_initial_state':live,'man_state_url':'http://127.0.0.1:8765/api/state','temp_dir':str(Path(__import__('tempfile').gettempdir())/'WinControl')}
    # A Chrome MCP snapshot takes several seconds on this PC; observe/send/decide budgets allow for it and a reconnect.
    prompt='['+exchange+'] '+initial_prompt(text,dict(live,temp_dir=context['temp_dir']))
    actions=[{'action':'OBSERVE_CHATGPT','samples':3,'timeout':90,'retries':2},{'action':'SEND_CHATGPT','text':prompt,'exchange_id':exchange,'timeout':120,'retries':0},{'action':'WINCONTROL_DECIDE','exchange_id':exchange,'timeout':120,'retries':0}]
    submitted=self.client.request('/submit',{'actions':actions,'project':None,'stage':'WinControl','context':context,'exclusive':True},timeout=10)
    return {'intent':'WINCONTROL_CHATGPT_LOOP','summary':'Đã gửi nhiệm vụ đến ChatGPT qua Chrome DevTools MCP; Agent thực thi từng bước, quan sát và gửi kết quả lại.','task_id':submitted['task_id']}
  if cmd=='studio_attach':
   from .studio_workflow import workflow as studio_workflow,validate_url
   q=self.queue_getter();p=q.get(data['project'])
   if p['status'] in ('running','paused'):raise ValueError('Dừng dự án trước khi gắn Studio')
   browser=data.get('browser','edge');profile=data.get('browser_profile') or 'Default'
   if browser=='chrome' and profile!='Default':raise ValueError('Bản này chỉ xác minh profile Edge; Chrome chỉ dùng cửa sổ đã chọn')
   if not self.snapshot().get('online'):raise ValueError('Windows Agent chưa kết nối')
   if browser=='edge':
    report=self.client.request('/inspect',{'action':'LIST_EDGE_PROFILES','target_app':'edge'},timeout=7)
    profiles=report.get('result',{}).get('profiles',[])
    match=next((r for r in profiles if r['directory']==profile),None)
    if not match:raise ValueError('Profile Edge không tồn tại')
    profile_name=match['name']
   else:profile_name='Default'
   sid=str(data.get('studio_project_id',''));url=validate_url(str(data.get('studio_url','')))
   metadata=json.loads((Path(p['folder'])/'project.json').read_text(encoding='utf8'))
   if metadata.get('simulation_test_key'):raise ValueError('Chọn dự án thật, không dùng project TEST cho Studio')
   # "Dự án mới": YouTube link / rewrite request travel with the run context (never the e-mail or page text).
   extra={k:v for k,v in (data.get('studio_extra') or {}).items() if k in ('studio_youtube_url','studio_rewrite','studio_rewrite_style','studio_language','studio_story_engine','studio_story_mode','studio_channel_name','studio_story_note')}
   base_context=dict(data.get('context') or {},**extra) if (data.get('context') or extra) else None
   lanes=(data.get('work_config') or {}).get('lanes') or []
   if browser=='edge' and lanes:
    known={r['directory'] for r in profiles}
    missing=[x['profile'] for x in lanes if x['browser']=='edge' and x['profile'] not in known]
    if missing:raise ValueError('Không có hồ sơ Edge: '+', '.join(missing))
   actions,context=studio_workflow(sid,url,browser,profile,p['folder'],metadata.get('script',''),base_context,stages=data.get('stages',metadata.get('studio_stages',['analysis'])),work_config=data.get('work_config'),name=p['name'])
   context['manager_project_id']=p['id'];context['project_name']=p['name']
   # The project's own image style (kept in Manager) is the one Studio uses for this run.
   style=str(metadata.get('image_style') or '').strip()
   if style:
    from .studio_workflow import StudioAPI
    if str(StudioAPI().request(sid).get('stylePrompt') or '').strip()!=style:StudioAPI().request(sid,'/settings',{'stylePrompt':style})
   if context.get('work_config'):
    from .studio_workflow import StudioAPI
    current=StudioAPI().request(sid)
    if current.get('activeJob') or current.get('imageJobs'):raise ValueError('Studio đang có tác vụ; hoàn tất/đối soát trước khi tạo workflow mới')
    context['planned_studio_updated_at']=current.get('updatedAt')
   if context['studio_stages']==['images'] and not context.get('work_config'):
    from .studio_workflow import StudioAPI
    from .studio_images import rows
    current=StudioAPI().request(sid);scenes=rows(current)
    if not scenes or any(p.get('status')!='complete' for p in current.get('parts',[])) or any(not scene.get('prompt') for _,scene in scenes):raise ValueError('Dự án chưa có đủ scene/prompt. Chọn Phân tích — Phân cảnh trước.')
   for other in q.list():
    if other['id']==p['id']:continue
    other_path=Path(other['folder'])/'project.json'
    try:other_meta=json.loads(other_path.read_text(encoding='utf8'))
    except (OSError,ValueError):continue
    if not other_meta.get('studio_duplicate_of') and other_meta.get('studio_project_id')==sid:raise ValueError('Studio project ID này đã liên kết với dự án khác')
   q.bind_studio(p['id'],sid,url,browser,profile)
   q.set_browser(p['id'],browser,profile,profile_name)
   metadata.update(browser=browser,browser_profile=profile,browser_profile_name=profile_name,studio_project_id=sid,studio_url=url,studio_stages=context['studio_stages'],work_config=context.get('work_config'))
   from .studio_workflow import atomic
   atomic(Path(p['folder'])/'project.json',metadata)
   # The project's older unfinished Studio task is retired first, so only the new workflow can ever run.
   old=[t for t in self.snapshot().get('tasks',[]) if t.get('project')==p['id'] and t.get('context',{}).get('studio_project_id') and t['status'] not in ('completed','superseded')]
   if any(t['status'] in ('running','waiting') for t in old):raise ValueError('Task Studio cũ của dự án vẫn đang chạy; dừng dự án trước khi gắn workflow mới')
   for t in old:self.client.request('/supersede',{'task_id':t['id'],'by':'mới'})
   result=self.client.request('/submit',{'actions':actions,'context':context,'project':p['id'],'held':True})
   q.attach_automation(p['id'],result['task_id']);q.stop(p['id']);self.ensure_bridge();return result
  if cmd=='start_agent':self.client.restart();return {'ok':True}
  if cmd=='stop_agent':
   self.queue_getter().stop_all();self.client.stop(terminate=True);return {'ok':True}
  if cmd=='stop':self.stop_all();return {'ok':True}
  if cmd=='settings':
   if any(t['status']=='running' for t in self.snapshot().get('tasks',[])):raise ValueError('Dừng task trước khi đổi cài đặt Agent')
   settings={}
   for app in ('chrome','capcut'):
    p=str(data.get(app+'_path','')).strip()
    if p and Path(p).name.lower()!=app+'.exe':raise ValueError('Đường dẫn phải kết thúc bằng '+app+'.exe')
    settings[app+'_path']=p
   self.home.mkdir(parents=True,exist_ok=True);path=self.home/'settings.json';temp=path.with_suffix('.tmp');temp.write_text(json.dumps(settings),encoding='utf8');temp.replace(path)
   self.client.stop(terminate=True);self.client.restart();return {'ok':True}
  if cmd=='project_browser':
   q=self.queue_getter();p=q.get(data['project']);browser=data.get('browser')
   if browser not in ('chrome','edge'):raise ValueError('Chọn Chrome hoặc Edge')
   profile=str(data.get('browser_profile') or 'Default')
   if browser=='edge':
    r=self.client.request('/inspect',{'action':'LIST_EDGE_PROFILES','target_app':'edge'},timeout=7)
    rows=r.get('result',{}).get('profiles',[])
    match=next((x for x in rows if x['directory']==profile),None)
    if not r.get('success') or not match:raise ValueError('Profile Edge không tồn tại')
    name=match['name']
   else:name=profile
   q.set_browser(p['id'],browser,profile,name);return {'ok':True}
  if not self.snapshot().get('online'):raise ValueError('Windows Agent chưa kết nối. Kiểm tra trạng thái và nhật ký khởi động.')
  if cmd=='edge_diagnostics':return self.client.request('/inspect',{'action':'EDGE_DIAGNOSTICS','target_app':'edge','browser_profile':data.get('browser_profile')},timeout=23)
  if cmd=='edge_profiles':return self.client.request('/inspect',{'action':'LIST_EDGE_PROFILES','target_app':'edge'},timeout=7)
  if cmd=='ping':return self.client.request('/state')
  if cmd=='resume':return self.client.request('/resume',{'task_id':data['task_id']})
  if cmd=='start':return self.client.request('/start',{})
  if cmd=='test' and data.get('kind') in ('windows','processes','find','check'):
   kind=data['kind'];action={'windows':'LIST_WINDOWS','processes':'LIST_PROCESSES','find':'LIST_WINDOWS','check':'CHECK_PROCESS'}[kind]
   body={'action':action}
   if kind in ('find','check'):body['target_app']=data.get('app','chrome')
   if data.get('browser_profile'):body['browser_profile']=data['browser_profile']
   return self.client.request('/inspect',body,timeout=7)
  if cmd in ('test','submit'):
   actions=workflow(data.get('kind'),data.get('app','chrome'),data.get('url','https://example.com'),data.get('hwnd') or None,data.get('browser_profile')) if cmd=='test' else data.get('actions')
   if len(actions or [])==1 and actions[0].get('action')=='OPEN_APP' and actions[0].get('target_app')=='edge':
    profile=actions[0].get('browser_profile')
    existing=next((t for t in self.snapshot().get('tasks',[]) if t['status'] in ('running','waiting') and len(t['actions'])==1 and t['actions'][0].get('action')=='OPEN_APP' and t['actions'][0].get('target_app')=='edge' and t['actions'][0].get('browser_profile')==profile),None)
    if existing:
     if existing['status']=='waiting':self.client.request('/start',{})
     return {'task_id':existing['id'],'already_pending':True}
   pid=data.get('project') or None
   if pid:
    q=self.queue_getter();p=q.get(pid)
    if p['status'] in ('running','paused'):raise ValueError('Dừng dự án trước khi gắn workflow')
    app=data.get('app','chrome');profile=data.get('browser_profile') or 'Default'
    if app in ('chrome','edge') and (p.get('browser','chrome')!=app or p.get('browser_profile','Default')!=profile):raise ValueError('Trình duyệt/profile không khớp dự án. Lưu lựa chọn cho dự án trước khi gắn workflow.')
   result=self.client.request('/submit',{'actions':actions,'project':pid,'held':bool(pid),'context':data.get('context')})
   if pid:
    self.queue_getter().attach_automation(pid,result['task_id']);self.ensure_bridge()
   else:self.client.request('/start',{})
   return result
  raise ValueError('Lệnh Automation không hợp lệ')
 def load_auto_retries(self):
  try:return {tuple(k.split('|',1)):int(v) for k,v in json.loads((self.home/'auto_retry.json').read_text(encoding='utf8')).items()}
  except (OSError,ValueError,AttributeError):return {}
 def save_auto_retries(self):
  # Kept on disk so a MAN restart does not grant a workflow new automatic tries.
  try:
   self.home.mkdir(parents=True,exist_ok=True);tmp=self.home/'auto_retry.tmp'
   tmp.write_text(json.dumps({'|'.join(k):v for k,v in self.auto_retries.items()}),encoding='utf8');tmp.replace(self.home/'auto_retry.json')
   return True
  except OSError:return False
 def auto_retry_safe(self,task):
  """Stricter than review_resolvable: a Studio step needs its journal, and no command, including the parallel
  lanes' part/image/rewrite posts, may have an unknown outcome."""
  c=task.get('context',{})
  if not c.get('studio_project_id') or not c.get('studio_folder') or not c.get('studio_run_id'):return False
  path=Path(c['studio_folder'])/'analysis'/('manager_'+c['studio_run_id']+'.json')
  if not str(task.get('current_action','')).startswith('STUDIO_'):return not path.exists()
  try:journal=json.loads(path.read_text(encoding='utf8'))
  except (OSError,ValueError):return False
  pending=list((journal.get('commands') or {}).values())+list(((journal.get('lanes') or {}).get('items') or {}).values())
  return not any(isinstance(v,dict) and v.get('state')=='intent' for v in pending)
 def auto_retry(self,now=None):
  """A run that failed for a passing reason (timeout, lost tab, Studio busy) is put back in the queue by itself,
  at most AUTO_RETRY_MAX times per workflow and AUTO_RETRY_AFTER seconds after it failed. A run whose last step has
  an unknown outcome (needs_review) is never retried here: that stays the user's call. Returns the projects retried."""
  import datetime
  now=time.time() if now is None else now;q=self.queue_getter();tasks=None;done=[]
  for p in q.list():
   if p['status']!='failed' or p.get('execution_mode')!='automation' or not p.get('automation_task_id'):continue
   key=(p['id'],p['automation_task_id'])
   if self.auto_retries.get(key,0)>=AUTO_RETRY_MAX:continue
   try:failed_at=datetime.datetime.fromisoformat(str(p.get('updated_at'))).timestamp()
   except ValueError:continue
   if now-failed_at<AUTO_RETRY_AFTER:continue
   if tasks is None:tasks={t['id']:t for t in self.snapshot().get('tasks',[])}
   t=tasks.get(p['automation_task_id'])
   if not t or t.get('status') not in ('failed','timeout'):continue
   # Only when the Studio journal proves no command has an unknown outcome (the same proof Retry needs for a
   # reviewed run); otherwise a retry could re-send a POST Studio may already have received.
   if not self.auto_retry_safe(t):continue
   # The try is written down before it is made: if it cannot be recorded, no automatic try happens.
   self.auto_retries[key]=self.auto_retries.get(key,0)+1
   if not self.save_auto_retries():self.auto_retries[key]-=1;continue
   self.retry_projects(p['id']);q.retry_errors(p['id']);done.append(p['id'])
  return done
 def retry_projects(self,pid=None):
  q=self.queue_getter();tasks={t['id']:t for t in self.snapshot().get('tasks',[])}
  for p in q.list():
   if p['status']=='failed' and p.get('execution_mode')=='automation' and (not pid or pid==p['id']):
    t=tasks.get(p.get('automation_task_id'))
    if not t or t['status']=='needs_review' and not self.review_resolvable(t):raise ValueError('Task cần kiểm tra thủ công, không tự chạy lại thao tác chưa rõ kết quả')
    body={'task_id':t['id'],'retry':True}
    if t.get('context',{}).get('studio_project_id'):body.update(self.reconcile_studio(p,t))
    self.client.request('/requeue',body,timeout=10)
  self.refresh_tasks()
 def resume_studio(self,pids):
  """Resume/Start of a paused, stopped or failed Studio run: REFRESH -> RECONCILE -> VALIDATE first.
  Not a retry: errored parts are not re-sent, only the watchdog starts fresh."""
  q=self.queue_getter();tasks={t['id']:t for t in self.snapshot().get('tasks',[])}
  for pid in [x for x in pids if x]:
   try:p=q.get(pid)
   except ValueError:continue
   t=tasks.get(p.get('automation_task_id'))
   if p.get('execution_mode')!='automation' or not t or not t.get('context',{}).get('studio_project_id'):continue
   if t['status'] not in ('paused','stopped','failed','timeout') and not(t['status']=='needs_review' and self.review_resolvable(t)):continue
   body={'task_id':t['id'],'retry':False};body.update(self.reconcile_studio(p,t))
   self.client.request('/requeue',body,timeout=10)
  self.refresh_tasks()
 def review_resolvable(self,task):
  """A Studio task in needs_review may be reconciled and resumed only when its journal proves every
  command Manager sent was confirmed by Studio (no POST with an unknown outcome)."""
  c=task.get('context',{})
  if not c.get('studio_project_id'):return False
  path=Path(c['studio_folder'])/'analysis'/('manager_'+c['studio_run_id']+'.json')
  # Stopped before any Studio step (e.g. opening Edge, a stale lock): nothing was sent, safe to resume.
  if not str(task.get('current_action','')).startswith('STUDIO_'):return not path.exists()
  try:journal=json.loads(path.read_text(encoding='utf8'))
  except FileNotFoundError:return True
  except (OSError,ValueError):return False
  return not any(v.get('state')=='intent' for v in journal.get('commands',{}).values())
 def refresh_tasks(self):
  try:
   state=self.client.request('/state',timeout=3)
   with self.client.lock:self.client.cache.update(tasks=state.get('tasks',self.client.cache.get('tasks',[])))
  except Exception:pass
 def reconcile_studio(self,project,task):
  """REFRESH -> RECONCILE -> VALIDATE before RESUME. The stored error is never the source of truth."""
  from .studio_reconcile import refresh,reconcile,validate,read_presence,is_script_error
  from .studio_workflow import atomic
  import time
  c=task['context'];session,tab=refresh(c['studio_project_id']);facts=reconcile(session,tab)
  try:run_tab=bool(read_presence(c['studio_project_id'],c.get('studio_run_id')).get('studio_tab_open'))
  except Exception:run_tab=False
  names=[a['action'] for a in task['actions']];index=task['next_action'];action=names[index] if index<len(names) else None
  code,message=validate(facts,action)
  # Only block when Studio's live tab proves nothing is there; otherwise the resumed step waits and re-reads.
  # A project made from a YouTube link gets its script from the transcript pipeline itself.
  blocked=bool(code) and facts['transcript_known'] and not c.get('studio_youtube_url')
  report=dict(facts,task_id=task['id'],previous_error=task.get('error'),previous_action=action,run_tab_open=run_tab,error_code=code,message=message,
   decision='blocked' if blocked else 'resolved' if is_script_error(task.get('error')) and facts['script_content_exists'] else 'resume',at=time.time())
  atomic(Path(project['folder'])/'analysis'/'studio_reconcile.json',report)
  if blocked:raise ValueError(code+': '+message)
  return {'reconcile':facts,'run_tab_open':run_tab,'journal_clear':self.review_resolvable(task)}
 def stop_all(self):
  self.queue_getter().stop_all()
  if self.client.process and self.client.process.poll() is None:self.client.stop()
 def screenshot(self,name):
  if not re.fullmatch(r'[a-f0-9-]{36}\.png',name):raise ValueError('Tên ảnh không hợp lệ')
  return (self.home/'screenshots'/name).read_bytes()
 def close(self):
  if self.bridge:self.bridge.close()
  self.client.close()
