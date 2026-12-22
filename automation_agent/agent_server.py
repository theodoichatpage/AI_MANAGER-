import json,os,secrets,threading,time,sys
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from .runtime import AgentRuntime
from .action_executor import ActionExecutor
from .build_identity import identity
from .windows_api_contract import audit

class AgentServer(ThreadingHTTPServer):
 daemon_threads=True
 def __init__(self,port,token,home,settings=None):
  self.api_contract=audit();self.agent_identity=identity();self.token=token;self.started=time.time();self.runtime=AgentRuntime(home,settings);self.home=home
  super().__init__(('127.0.0.1',port),AgentHandler)

class AgentHandler(BaseHTTPRequestHandler):
 def log_message(self,*a):pass
 def reply(self,status,body):
  b=json.dumps(body,ensure_ascii=False).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
 def authorized(self):return secrets.compare_digest(self.headers.get('Authorization',''),'Bearer '+self.server.token)
 def do_GET(self):
  if not self.authorized():return self.reply(403,{'error':'Forbidden'})
  r=self.server.runtime
  if self.path=='/state':return self.reply(200,{'online':True,'agent_identity':self.server.agent_identity,'windows_api_contract':self.server.api_contract,'windows':sys.platform=='win32','pid':os.getpid(),'uptime':time.time()-self.server.started,'current_task':r.current,'wincontrol_task':r.wc_current,'enabled':r.enabled,'storage_error':r.storage_error,**r.history()})
  self.reply(404,{'error':'Not found'})
 def do_POST(self):
  if not self.authorized():return self.reply(403,{'error':'Forbidden'})
  try:
   n=int(self.headers.get('Content-Length','0'))
   if not 0<=n<=1_000_000:raise ValueError('Payload quá lớn')
   data=json.loads(self.rfile.read(n) or b'{}');r=self.server.runtime
   if self.path=='/inspect':
    if data.get('action') not in ('LIST_WINDOWS','LIST_PROCESSES','CHECK_PROCESS','LIST_EDGE_PROFILES','EDGE_DIAGNOSTICS'):raise ValueError('Inspect chỉ cho phép đọc trạng thái')
    result=ActionExecutor(self.server.home).run('inspection',dict(data,timeout=20 if data.get('action')=='EDGE_DIAGNOSTICS' else 5),{},threading.Event())
    if data.get('action')=='EDGE_DIAGNOSTICS':
     result.setdefault('result',{}).update(agent_identity=self.server.agent_identity,windows_api_contract=self.server.api_contract)
    return self.reply(200,result)
   if self.path=='/submit':
    if data.get('exclusive'):
     # WinControl: one user task at a time in its own lane; production keeps running and is not started by it.
     with r.lock:
      if not (data.get('context') or {}).get('wincontrol_task'):raise ValueError('Exclusive submit is for WinControl tasks')
      active=[t for t in r.store.list() if t['status'] in ('running','waiting') and t.get('context',{}).get('wincontrol_task')]
      if r.wc_current or active:raise ValueError('WinControl đang có nhiệm vụ chạy; chờ xong hoặc dừng nhiệm vụ đó')
      tid=r.store.submit(data['actions'],data.get('project'),data.get('stage','Automation'),data.get('context'),initial_status='waiting')
    else:tid=r.store.submit(data['actions'],data.get('project'),data.get('stage','Automation'),data.get('context'),initial_status='held' if data.get('held') else 'waiting')
    return self.reply(200,{'task_id':tid})
   if self.path=='/requeue':
    with r.store.lock,r.store.db:
     t=r.store.get(data['task_id'])
     reviewed=t['status']=='needs_review' and isinstance(data.get('reconcile'),dict) and bool(data.get('journal_clear'))
     # timeout: the worker was killed after a slow step; unsure commands are still guarded by the Studio journal.
     if t['status'] not in ('failed','timeout','paused','stopped','held') and not reviewed:raise ValueError('Task cần kiểm tra thủ công hoặc chưa dừng')
     if t.get('context',{}).get('studio_project_id'):
      if data.get('retry',True):t['context']['studio_retry_epoch']=int(t['context'].get('studio_retry_epoch',0))+1
      if isinstance(data.get('reconcile'),dict):
       from .studio_reconcile import prepare_resume
       prepare_resume(t,data['reconcile'],bool(data.get('run_tab_open')))
     t.update(status='held',in_flight=False);r.store.save(t)
    return self.reply(200,{'ok':True})
   if self.path=='/release':
    with r.lock,r.store.lock,r.store.db:
     t=r.store.get(data['task_id'])
     if t['status'] not in ('held','paused','stopped') and not(t['status']=='needs_review' and t.get('context',{}).get('work_config')):raise ValueError('Task không thể bắt đầu lại; chỉ đối soát Studio read-before-send được Resume')
     t.update(status='waiting',in_flight=False);r.store.save(t)
    r.start();return self.reply(200,{'ok':True})
   if self.path=='/start':r.start();return self.reply(200,{'ok':True})
   if self.path=='/pause':r.pause();return self.reply(200,{'ok':True})
   if self.path=='/stop':r.stop();return self.reply(200,{'ok':True})
   if self.path=='/resume':
    wincontrol=bool(r.store.get(data['task_id']).get('context',{}).get('wincontrol_task'))
    r.store.resume(data['task_id'])
    if not wincontrol:r.start()
    return self.reply(200,{'ok':True})
   if self.path=='/supersede':
    with r.lock:r.store.supersede(str(data.get('task_id','')),str(data.get('by','')))
    return self.reply(200,{'ok':True})
   if self.path=='/cancel':return self.reply(200,r.cancel_task(str(data.get('task_id',''))))
   self.reply(404,{'error':'Not found'})
  except Exception as e:self.reply(400,{'error':str(e)})

def main():
 home=Path(os.environ['AI_MANAGER_AGENT_HOME']);home.mkdir(parents=True,exist_ok=True)
 settings=json.loads(os.environ.get('AI_MANAGER_AGENT_SETTINGS','{}'));parent=int(os.environ.get('AI_MANAGER_PARENT_PID','0'))
 server=AgentServer(int(os.environ['AI_MANAGER_AGENT_PORT']),os.environ['AI_MANAGER_AGENT_TOKEN'],home,settings)
 if parent:
  def parent_watch():
   while True:
    time.sleep(2)
    try:
     import psutil
     alive=psutil.Process(parent).is_running()
    except Exception:alive=False
    if not alive:
     server.runtime.stop();server.shutdown();return
  threading.Thread(target=parent_watch,daemon=True).start()
 try:server.serve_forever()
 finally:server.runtime.close();server.server_close()
if __name__=='__main__':main()
