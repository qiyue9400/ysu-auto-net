"""API operation coordinator. Serial browser ownership, durable caps, no Tk calls off-thread."""
import asyncio
from datetime import datetime,timedelta
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import threading
import time
import uuid
import sys
from api_schema import ApiError,ROUTES,SCRIPTS,ACTIONS,openapi
from api_server import JobStore,start_http,restrict_file,DEFAULT_PORT
from diagnostics import durable_write,Diagnostics
from network import probe,current_ssid
from network_status import wlan_snapshot,connect_profile,normalize_priorities,SERVICES
from portal import Portal,LocalOCR,Result
from safety import VERSION,Denied,Cancelled,save_settings,Ledger
from coordination import operation_lock

def flush_dns():
    import subprocess
    command=Path(os.environ.get('SystemRoot','C:/Windows'))/'System32/ipconfig.exe'
    result=subprocess.run([str(command),'/flushdns'],capture_output=True,creationflags=0x08000000,timeout=5)
    return dict(flushed=result.returncode==0,detail='DNS 缓存已清理' if result.returncode==0 else '清理未完成，可能需要系统权限；未修改 DNS 服务器')

class ApiTun:
    def __init__(self,folder,action):self.path=Path(folder)/'api-tun-restore.json';self.action=action
    def state(self):
        from proxy_guard import api,CLASH_DIR
        folder=Path(os.environ.get('APPDATA',''))/CLASH_DIR
        return folder,api(folder,'/configs')
    def set(self,enabled,temporary=True):
        from proxy_guard import api,setting
        folder,configs=self.state();before=bool(configs.get('tun',{}).get('enable'))
        preference=setting((folder/'verge.yaml').read_text('utf-8'),'enable_tun_mode')
        if temporary and not self.path.exists():
            durable_write(self.path,json.dumps(dict(previous=before,expected=before,preference=preference)).encode())
        if self.path.exists():
            row=json.loads(self.path.read_text('utf-8'));row['expected']=enabled
            durable_write(self.path,json.dumps(row).encode())
        api(folder,'/configs','PATCH',{'tun':{'enable':enabled}})
        actual=bool(api(folder,'/configs').get('tun',{}).get('enable'))
        if actual!=enabled:raise ApiError(503,'tun_unconfirmed','Clash 未确认目标 TUN 状态；恢复标记保留')
        if not temporary:self.path.unlink(missing_ok=True)
        dns=None
        if before and not actual:
            try:dns=flush_dns()
            except Exception as exc:dns={'flushed':False,'detail':type(exc).__name__}
        self.action('API 设置 Clash TUN','已核实',detail=('开启' if enabled else '关闭')+'；'+('临时修改' if temporary else '保留运行时状态'))
        return dict(enabled=actual,temporary=temporary,changed=before!=actual,dns=dns)
    def restore(self):
        from proxy_guard import api,setting
        if not self.path.exists():return True
        try:
            row=json.loads(self.path.read_text('utf-8'));folder,configs=self.state()
            preference=setting((folder/'verge.yaml').read_text('utf-8'),'enable_tun_mode')
            current=bool(configs.get('tun',{}).get('enable'))
            if preference!=row['preference'] or current!=row['expected']:
                self.action('API 恢复 TUN','尊重手动状态',detail='检测到接管以外的设置变化');self.path.unlink();return True
            api(folder,'/configs','PATCH',{'tun':{'enable':row['previous']}})
            if bool(api(folder,'/configs').get('tun',{}).get('enable'))!=row['previous']:return False
            self.path.unlink();self.action('API 恢复 TUN','已核实');return True
        except Exception as exc:
            self.action('API 恢复 TUN','未确认',detail=type(exc).__name__+'；标记保留，下次启动恢复');return False

def recover_api_tun(folder,logger):
    def action(label,result,**kw):logger.info(label+'：'+result+'；'+kw.get('detail',''))
    return ApiTun(folder,action).restore()

class ApiController:
    def __init__(self,app,port=DEFAULT_PORT):
        from api_browser import ApiBrowser
        self.app=app;self.folder=Path(app.folder);self.base_url=''
        self.jobs=JobStore(self.folder/'api-jobs.db');self.pending=queue.Queue(maxsize=24)
        self.lock=threading.RLock();self.owner=None;self.cancel=threading.Event();self.closed=threading.Event();self.shutdown_requested=threading.Event()
        self.cancelled=set();self.current_job=None;self.current_path='';self.attempt_id=None;self.portal=None;self.recording=None;self.trace=None
        self.ocr=LocalOCR();self.tun=ApiTun(self.folder,self.action);self.browser=ApiBrowser(self)
        self.server=None;self.http_thread=None;self.thread=None;self.error='';self.last_probe=None;self.service=None
        self.artifacts={};self.wifi_cooldowns={};self.started=time.time();self.desired_port=port
        self.lease_watch=None
        self.operation_lock=operation_lock(app);self.operation_owned=False
    def start(self):
        try:
            stale=self.folder/'api-control.json'
            if stale.exists():
                self.app.log('检测到上次 接口操作未正常释放；旧会话已失效，不重放操作，按原设置恢复监控',kind='api')
                stale.unlink()
            self.server,self.http_thread=start_http(self,self.desired_port)
            info=dict(base_url=self.base_url,api_base=self.base_url+'/api/v1',authentication='none',version=VERSION,pid=os.getpid(),
                      sdk=str((Path(sys.executable).parent/'source/api_client.py') if getattr(sys,'frozen',False) else Path(__file__).parent/'api_client.py'),scope='loopback-only',coordination='automatic')
            path=self.folder/'api-connection.json';durable_write(path,json.dumps(info,ensure_ascii=False,indent=2).encode('utf-8'));restrict_file(path)
            self.thread=threading.Thread(target=self.work,name='api-operations',daemon=True);self.thread.start()
            self.app.log('本机 API 已启动：'+self.base_url+'；仅本机免密，禁止校园网下线操作',kind='api')
        except BaseException:
            if self.server:self.server.shutdown();self.server.server_close()
            self.closed.set();raise
    def request_shutdown(self):
        self.shutdown_requested.set();self.cancel.set()
        if self.owner:self.owner['resume']=False
    def request_cancel(self,resume=False):
        with self.lock:
            with self.pending.mutex:queued=list(self.pending.queue)
            targets=[item[0] for item in queued if (self.match_route('POST',item[1]) or {}).get('session') or item[1].endswith('/control/takeover')]
            if self.current_job and ((self.match_route('POST',self.current_path) or {}).get('session') or self.current_path.endswith('/control/takeover')):targets.append(self.current_job)
            self.cancelled.update(targets)
            active=bool(self.owner or targets)
            if not active:return dict(requested=False,detail='当前没有接口修复操作；接口仍可调用，监控保持原状态')
            if self.owner:self.owner['resume']=resume
            self.cancel.set()
            return dict(requested=True,detail='正在停止本轮接口操作；接口仍可调用，软件持续监测网络')
    def control_valid(self):
        with self.lock:return bool(self.owner and self.owner['expires_at']>time.time() and not self.cancel.is_set() and not self.shutdown_requested.is_set())
    def require_control(self,session=None):
        with self.lock:
            if not self.control_valid() or session is not None and self.owner['id']!=session:
                raise ApiError(409,'control_required','本轮操作已停止或会话已过期；请查询状态后重新提交新操作')
    def control_status(self):
        with self.lock:
            return dict(active=self.control_valid(),session_id=self.owner['id'] if self.owner else None,
                        expires_at=self.owner['expires_at'] if self.owner else None,attempt_id=self.attempt_id,
                        busy=bool(self.owner),phase=('stopping' if self.cancel.is_set() else 'working' if self.operation_owned else 'waiting') if self.owner else 'idle',
                        coordination='automatic',monitor_paused=False)
    def match_route(self,method,path):
        for route in ROUTES:
            pattern=re.sub(r'\{[a-z_]+\}',r'[A-Za-z0-9_-]+',route['path'])
            if method==route['method'] and re.fullmatch(pattern,path):return route
        return None
    def submit(self,path,body,key,session):
        spec=self.match_route('POST',path)
        if not spec:raise ApiError(404,'not_found','接口不存在')
        # Persistent idempotency is checked before ownership so a lost response
        # can be retrieved even after the lease was released.
        ident,fresh=self.jobs.create(path,body,key)
        if not fresh:return self.jobs.get(ident)
        try:
            if spec['session']:
                if session:self.require_control(session)
                with self.lock:
                    if self.control_valid():self.owner['expires_at']=time.time()+self.owner['ttl']
            if path.endswith('/control/heartbeat'):
                with self.lock:
                    if self.control_valid():self.owner['expires_at']=time.time()+self.owner['ttl']
                self.jobs.update(ident,'succeeded',self.control_status());return self.jobs.get(ident)
            if re.fullmatch(r'/api/v1/jobs/[A-Za-z0-9_-]+/cancel',path):
                target=path.split('/')[-2];state=self.jobs.get(target)
                with self.lock:
                    self.cancelled.add(target)
                    if self.current_job==target:self.cancel.set()
                self.jobs.update(ident,'succeeded',dict(cancellation_requested=True,target=target));return self.jobs.get(ident)
            if path.endswith('/control/release') or path.endswith('/auth/attempts/cancel'):self.request_cancel(resume=bool(self.app.cfg.get('monitor_enabled',True)))
            self.pending.put_nowait((ident,path,body,session))
        except Exception as exc:
            code=exc.code if isinstance(exc,ApiError) else 'queue_full' if isinstance(exc,queue.Full) else 'request_failed'
            message=exc.message if isinstance(exc,ApiError) else '任务队列已满，请等待当前操作完成'
            self.jobs.update(ident,'failed',error=dict(code=code,message=message))
        return self.jobs.get(ident)
    def action(self,label,result='进行中',**kw):
        if self.trace:return self.trace.event(label,result,**kw)
        return self.app.log(label+'：'+result+('；'+kw['detail'] if kw.get('detail') else ''),kind='api')
    def gui(self,op,params=None):
        if self.app.closing:raise ApiError(503,'closing','程序正在退出')
        call=dict(op=op,params=params or {},ready=threading.Event(),cancelled=False)
        self.app.events.put(('api_call',call))
        if not call['ready'].wait(6):
            call['cancelled']=True;raise ApiError(503,'ui_timeout','主界面未及时响应，本次界面操作已取消')
        if call.get('error'):raise ApiError(409,'ui_rejected',call['error'])
        return call.get('result',{})
    def work(self):
        loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
        try:
            while not self.shutdown_requested.is_set():
                if self.owner and (not self.control_valid()):loop.run_until_complete(self.release('接管超时或收到取消请求'))
                try:job=self.pending.get(timeout=.1)
                except queue.Empty:
                    loop.run_until_complete(asyncio.sleep(.05));continue
                ident,path,body,session=job
                if ident in self.cancelled:
                    self.jobs.update(ident,'cancelled',error={'code':'cancelled','message':'排队操作已取消'});continue
                self.current_job=ident;self.current_path=path;self.jobs.update(ident,'running');self.app.log('API 任务开始：'+path+'；'+ident,kind='api')
                final_state='succeeded';result=None;final_error=None
                try:
                    result=loop.run_until_complete(self.execute(path,body,session))
                    if ident in self.cancelled:
                        final_state='cancelled';final_error={'code':'cancelled','message':'已请求取消；操作可能已完成，请先查询实际状态'}
                    self.app.log('API 任务完成：'+path+'；'+ident,kind='api')
                except (Cancelled,asyncio.CancelledError):
                    final_state='cancelled';final_error={'code':'cancelled','message':'操作已取消；已预留的认证次数保留'}
                except Exception as exc:
                    code=exc.code if isinstance(exc,ApiError) else 'login_limit' if isinstance(exc,Denied) else 'operation_error'
                    message=exc.message if isinstance(exc,ApiError) else str(exc) if isinstance(exc,Denied) else type(exc).__name__+'；查看本机错误记录'
                    final_state='failed';final_error=dict(code=code,message=message)
                    self.app.log('API 任务失败：'+path+'；'+code,kind='api')
                    try:
                        loop.run_until_complete(self.capture_error(message,exc))
                    except Exception:pass
                finally:
                    self.current_job=None;self.current_path=''
                    # Short operations and completed attempts release their turn
                    # automatically. A live browser or temporary TUN change may
                    # span several calls; the idle watchdog is their backstop.
                    if self.owner and not self.owner.get('compat_hold') and self.attempt_id is None and not self.browser.snapshot.get('open') and not self.tun.path.exists():
                        try:loop.run_until_complete(self.release('本轮接口操作结束'))
                        except Exception:
                            final_state='failed';final_error={'code':'cleanup_error','message':'清理未完整确认；接口仍可查询，请查看本机日志'}
                    self.jobs.update(ident,final_state,result,final_error)
        except Exception as exc:
            self.error=type(exc).__name__;self.app.log('API 执行线程停止：'+self.error+'；自动监控独立保留',kind='api')
        finally:
            self.cancel.set()
            try:loop.run_until_complete(self.release('API 关闭',resume=False if self.shutdown_requested.is_set() or self.app.closing else None))
            except Exception:pass
            while True:
                try:
                    ident,*_=self.pending.get_nowait();self.jobs.update(ident,'cancelled',error={'code':'shutdown','message':'API 已关闭，不重放操作'})
                except queue.Empty:break
            if self.server:self.server.shutdown();self.server.server_close()
            loop.run_until_complete(loop.shutdown_asyncgens());loop.close();self.closed.set()
    async def capture_error(self,message,exc=None):
        diag=Diagnostics(self.folder,dict(self.app.cfg),self.attempt_id)
        if self.browser.page and not self.browser.page.is_closed():
            ref=await diag.capture(self.browser.page,'api_error',message,'接口操作',exc)
        else:ref=diag.no_page('api_error',message,'接口操作',exc)
        self.app.log('API 错误诊断：'+ref,kind='diagnostic')
    def artifact_id(self,path):
        path=Path(path).resolve()
        try:relative=path.relative_to(self.folder.resolve())
        except ValueError:raise ApiError(403,'file_forbidden','资料路径不在数据目录内')
        if relative.parts[0] not in ('diagnostics','recordings','actions','api-evidence','outage_reports') or path.suffix.lower() not in ('.json','.jsonl','.png','.jpg','.avi','.mp4'):
            raise ApiError(403,'file_forbidden','仅开放已保存的故障资料')
        ident=hashlib.sha256(str(relative).encode('utf-8')).hexdigest()[:32]
        with self.lock:self.artifacts[ident]=path
        return ident
    def artifact_list(self):
        rows=[]
        for directory in ('diagnostics','recordings','actions','api-evidence','outage_reports'):
            for path in (self.folder/directory).glob('*/*/*'):
                if not path.is_file() or path.suffix.lower() not in ('.json','.jsonl','.png','.jpg','.avi','.mp4'):continue
                try:rows.append(dict(id=self.artifact_id(path),name=path.name,category=directory,size=path.stat().st_size,
                    modified_at=path.stat().st_mtime,download='/api/v1/artifacts/'+self.artifact_id(path)))
                except (OSError,ValueError,ApiError):continue
        return sorted(rows,key=lambda r:r['modified_at'],reverse=True)
    def artifact_path(self,ident):
        if ident not in self.artifacts:self.artifact_list()
        with self.lock:path=self.artifacts.get(ident)
        if not path or not path.is_file():raise ApiError(404,'artifact_not_found','未找到资料')
        self.artifact_id(path)  # Recheck resolved path in case a link was replaced.
        return path
    def save_capture(self,raw,source):
        folder=self.folder/'api-evidence'/datetime.now().strftime('%Y-%m-%d')/uuid.uuid4().hex
        folder.mkdir(parents=True);path=folder/(source+'.png');durable_write(path,raw)
        ident=self.artifact_id(path);self.action('API 保存截图','完成',detail=source)
        return dict(artifact_id=ident,download='/api/v1/artifacts/'+ident,source=source)
    def public_settings(self):
        cfg=self.app.cfg
        return {k:cfg.get(k) for k in ('service','wifi_list','prefer_wifi','auto_correct_service','autostart','monitor_enabled')}|dict(account_configured=bool(cfg.get('user')),password_configured=bool(cfg.get('password')))
    def read(self,path,query):
        from proxy_guard import inspect as inspect_proxy
        from api_schema import docs_text
        def number(name,default,maximum):
            try:return max(0,min(maximum,int(query.get(name,[default])[0])))
            except (ValueError,TypeError):raise ApiError(400,'invalid_query','分页参数需要整数')
        limit=number('limit',100,1000);offset=number('offset',0,1000000)
        def date(name,end=False):
            value=query.get(name,[''])[0]
            if not value:return None
            try:
                if re.fullmatch(r'\d{4}-\d\d-\d\d',value):
                    d=datetime.strptime(value,'%Y-%m-%d');return (d+timedelta(days=1) if end else d).timestamp()
                return float(value)
            except ValueError:raise ApiError(400,'invalid_date','日期使用 YYYY-MM-DD 或 Unix 秒')
        p=path.removeprefix('/api/v1')
        if p=='/status':
            state=self.app.telemetry.read() if getattr(self.app,'telemetry',None) else dict(getattr(self.app,'network_snapshot',{}))
            return dict(version=VERSION,uptime_seconds=int(time.time()-self.started),monitor_enabled=self.app.cfg.get('monitor_enabled',True),
                monitor_running=self.app.busy(),offline=getattr(self.app,'offline',False),network=state,
                service=self.service or getattr(self.app,'service_observation',None),quota=self.app.ledger.status(),control=self.control_status(),
                browser=dict(self.browser.snapshot),api=dict(base_url=self.base_url,port=self.server.server_port if self.server else None,error=self.error))
        if p=='/statistics':return self.app.ledger.statistics()
        if p=='/settings':return self.public_settings()
        if p=='/network/wifi':return self.app.telemetry.read() if getattr(self.app,'telemetry',None) else wlan_snapshot(True)
        if p=='/network/proxy':return inspect_proxy()
        if p=='/network/service':return self.service or getattr(self.app,'service_observation',None)
        if p=='/logs':
            rows=self.app.ledger.query_events(date('start'),date('end',True),query.get('offline_only',['false'])[0].lower()=='true')
            kind=query.get('kind',[''])[0]
            if kind:rows=[row for row in rows if row[1]==kind]
            return dict(total=len(rows),items=[dict(time=r[0],kind=r[1],offline=bool(r[2]),message=r[3]) for r in rows[offset:offset+limit]])
        if p=='/outages':
            rows=self.app.ledger.outage_timeline(date('start'),date('end',True));return dict(total=len(rows),items=rows[offset:offset+limit])
        if p=='/timeline':
            rows=self.app.ledger.axis_items(date('start'),query.get('attempts',['false'])[0].lower()=='true')
            end=date('end',True)
            if end is not None:rows=[row for row in rows if row['start']<end]
            return dict(total=len(rows),items=rows[offset:offset+limit])
        if p=='/attempts':
            with self.app.ledger._db() as db:
                rows=db.execute('SELECT id,ts,outcome,finished_at,detail FROM attempts WHERE account=? ORDER BY id DESC LIMIT ? OFFSET ?',
                    (self.app.ledger.account,limit,offset)).fetchall()
            return [dict(id=r[0],time=r[1],outcome=r[2],finished_at=r[3],detail=r[4]) for r in rows]
        if p=='/artifacts':
            rows=self.artifact_list();return dict(total=len(rows),items=rows[offset:offset+limit])
        if p=='/jobs':return self.jobs.recent(limit,offset)
        if p.startswith('/jobs/'):return self.jobs.get(p.rsplit('/',1)[1])
        if p=='/browser/state':return dict(self.browser.snapshot)
        if p=='/browser/scripts':return dict(scripts=SCRIPTS,actions=ACTIONS)
        if p=='/browser/scripts/source':
            name=query.get('module',['portal'])[0]
            if name not in ('portal','api_browser','api_client'):raise ApiError(400,'invalid_module','仅开放 portal/api_browser/api_client 的实现源码')
            source=(Path(sys.executable).parent/'source') if getattr(sys,'frozen',False) else Path(__file__).parent
            return dict(module=name,source=(source/(name+'.py')).read_text('utf-8'),format='python',executable_via_api=False)
        if p=='/openapi.json':return openapi(self.base_url)
        if p=='/capabilities':return dict(routes=ROUTES,actions=ACTIONS,limits=dict(auth_per_24h=5,auth_per_outage=5,recording_seconds=180,script_steps=40,script_seconds=60),docs=docs_text(self.base_url))
        raise ApiError(404,'not_found','接口不存在')

    async def takeover(self,body,compat=False):
        with self.lock:
            if self.owner:
                self.require_control();return self.control_status()
        ttl=body.get('ttl_seconds',180)
        if type(ttl) is not int or not 30<=ttl<=600:raise ApiError(400,'invalid_ttl','ttl_seconds 范围为 30~600')
        resume=bool(self.app.cfg.get('monitor_enabled',True))
        with self.lock:
            if self.current_job and self.current_job in self.cancelled:raise Cancelled()
            self.cancel.clear();self.owner=dict(id=uuid.uuid4().hex,ttl=ttl,expires_at=time.time()+ttl,resume=resume,compat_hold=compat)
        self.lease_watch=asyncio.create_task(self.watch_lease())
        try:
            self.gui('cooperate_begin')
            durable_write(self.folder/'api-control.json',json.dumps(dict(started_at=time.time(),resume=resume,coordination='automatic')).encode())
            self.action('接口操作自动协调','等待',detail='软件持续监测，仅等待当前网络修改或认证步骤安全结束')
            while not self.operation_lock.acquire(blocking=False):
                self.require_control();await asyncio.sleep(.1)
            self.operation_owned=True;self.require_control()
            self.action('接口操作自动协调','就绪',detail='仅串行执行网络修改；监控、日志和状态查询继续运行')
            return self.control_status()
        except BaseException:
            await self.release('操作等待已取消');raise

    async def watch_lease(self):
        while self.owner and not self.shutdown_requested.is_set():
            if time.time()>=self.owner['expires_at']:
                self.cancel.set();return
            await asyncio.sleep(.2)
        if self.shutdown_requested.is_set():self.cancel.set()

    async def begin_attempt(self):
        from action_trace import ActionTrace
        from media import Recording
        from proxy_guard import inspect as inspect_proxy
        self.require_control()
        if self.attempt_id is not None:raise ApiError(409,'attempt_active','本轮尚未结束，不能再预留一次')
        if not self.app.cfg.get('user') or not self.app.cfg.get('password'):raise ApiError(409,'credentials_missing','先在设置中保存学校账号密码')
        began=time.time();ident=self.app.ledger.reserve(self.cancel)
        self.attempt_id=ident
        try:
            self.trace=ActionTrace(self.folder,self.app.ledger.account,began,ident,self.app.log)
            self.trace.event('API 预留本轮认证次数','完成',detail='与自动监控共用最多5次额度')
            self.portal=Portal(self.folder,dict(self.app.cfg),self.cancel,self.app.log,self.ocr,ident,None,self.trace)
            # Also protect the original automatic reconnect browser when the
            # AI chooses auth/reconnect instead of structured browser actions.
            original_guard=self.portal.guard_route
            async def guarded_route(route):
                from api_browser import logout_request
                if logout_request(route.request.url,route.request.post_data):
                    self.action('API 校园网下线保护','拦截',detail='下线请求未发送')
                    await route.abort();return
                await original_guard(route)
            self.portal.guard_route=guarded_route
            # Explicit begin is the authorization boundary for an AI adapting
            # selectors to a changed school form. Network guard still permits
            # only ONE password request to the exact trusted HTTPS hosts.
            self.portal.post_armed=True
            try:
                self.recording=Recording(self.folder,self.app.ledger.account,began,dict(self.app.cfg),self.app.log,
                    on_end=lambda:self.app.events.put(('hide',)))
                self.recording.record['incident_kind']='api_control';self.recording.add_attempt(ident);self.recording.start()
                self.portal.recording=self.recording
                if self.browser.page and not self.browser.page.is_closed():await self.recording.attach(self.browser.page)
            except Exception as exc:
                self.recording=None;self.action('API 启动录屏','失败',detail=type(exc).__name__+'；认证上限仍生效')
            self.browser.form_used=False;self.browser.service_used=False
            return dict(attempt_id=ident,quota=self.app.ledger.status(),recording=bool(self.recording),detail='次数已实时保存；本轮密码请求最多一次')
        except BaseException:
            self.app.ledger.finish(ident,'exception','API 认证准备异常，已暂停',detail='预留后准备未完成，次数保留')
            self.attempt_id=None;self.portal=None;self.trace=None;raise

    async def prepare_manual_tun(self):
        from proxy_guard import inspect as inspect_proxy,owned_call
        state=await asyncio.to_thread(inspect_proxy)
        if state.get('tun'):
            if not state.get('controllable'):raise ApiError(409,'tun_uncontrollable','TUN 已开启但无法控制，不继续提交认证')
            await owned_call(lambda:self.tun.set(False,True))

    async def finish_result(self,result):
        ident=self.attempt_id
        if ident is None:return dict(kind=result.kind,detail=result.detail,service=result.service)
        try:
            if result.kind!='success' and self.portal:
                result=await self.portal.evidence(self.browser.page,result)
            detail=result.detail+('；诊断：'+result.diagnostic if result.diagnostic else '')
            self.app.ledger.finish(ident,result.kind,result.detail if result.pause else '',detail=detail)
            self.action('API 本轮认证结束',result.kind,detail=result.detail)
            if result.service:
                ssid=await asyncio.to_thread(current_ssid)
                self.service=dict(service=result.service,ssid=ssid,at=time.time())
                self.app.events.put(('service_observation',dict(self.service)))
            return dict(attempt_id=ident,kind=result.kind,detail=result.detail,service=result.service,pause=result.pause,
                        diagnostic=result.diagnostic,quota=self.app.ledger.status())
        finally:
            if self.recording and self.recording.active:await self.recording.finish('API 本轮结束，录屏保留')
            await self.browser.close()
            from proxy_guard import owned_call
            await owned_call(self.tun.restore)
            self.attempt_id=None;self.portal=None;self.recording=None;self.trace=None

    async def finish_attempt(self,cancelled=False):
        if self.attempt_id is None:return dict(active=False,detail='没有进行中的认证尝试')
        if cancelled:return await self.finish_result(Result('cancelled','本轮接口操作已取消，次数、冷却与录屏保留'))
        state=await asyncio.to_thread(probe)
        self.last_probe=dict(online=state.online,detail=state.detail,checks=list(state.checks),at=time.time())
        service=''
        if state.online:
            from service_guard import read_current_service
            proof=await read_current_service(self.folder,self.cancel,self.app.cfg.get('user',''))
            if proof:service=proof['service']
            target=self.app.cfg.get('service','中国电信')
            if service and service!=target:
                return await self.finish_result(Result('service_mismatch','外网可用，但学校运营商仍与目标不一致，停止重复切换',True,service=service))
            if self.browser.ctx and self.portal:await self.portal.save_session(self.browser.ctx,self.folder/'browser-state.dat')
            return await self.finish_result(Result('success','接口操作完成，真实外网已核实'+('，学校服务：'+service if service else '；运营商尚未回报'),service=service))
        return await self.finish_result(Result('api_unconfirmed','接口操作结束时外网仍不通，停止本轮，保留资料',True,service=service))

    async def release(self,reason,resume=None):
        with self.lock:owner=dict(self.owner) if self.owner else None
        try:
            if self.attempt_id is not None:await self.finish_attempt(True)
            await self.browser.close()
            from proxy_guard import owned_call
            restored=await owned_call(self.tun.restore)
            if owner:self.app.log('接口操作结束：'+reason+'；'+('TUN 恢复已确认' if restored else 'TUN 恢复标记保留'),kind='api')
        finally:
            if self.lease_watch:
                self.lease_watch.cancel()
                try:await self.lease_watch
                except asyncio.CancelledError:pass
                self.lease_watch=None
            with self.lock:self.owner=None
            if self.operation_owned:
                self.operation_lock.release();self.operation_owned=False
            (self.folder/'api-control.json').unlink(missing_ok=True)
            if owner and not self.app.closing and not self.shutdown_requested.is_set():
                desired=owner['resume'] if resume is None else resume
                self.gui('cooperate_end',dict(resume=desired))
        return dict(released=bool(owner),resumed=bool(owner and (owner['resume'] if resume is None else resume)))

    async def execute(self,path,body,session):
        p=path.removeprefix('/api/v1')
        if p=='/control/takeover':return await self.takeover(body,compat=True)
        if p in ('/control/release','/auth/attempts/cancel'):
            result=await self.release('客户端主动释放或取消')
            return result|dict(released=True,already_released=not result['released'])
        if p=='/monitor/stop':
            await self.release('停止监控',resume=False);return self.gui('stop')
        if p=='/monitor/start':
            return self.gui('start')
        if p=='/window/show':return self.gui('show')
        if p=='/window/hide':return self.gui('hide')
        if p=='/network/probe':
            state=await asyncio.to_thread(probe)
            self.last_probe=dict(online=state.online,captive=state.captive,detail=state.detail,checks=list(state.checks),at=time.time())
            return dict(self.last_probe)
        if p=='/network/wifi/refresh':
            if getattr(self.app,'telemetry',None):self.app.telemetry.request_refresh()
            return dict(requested=True,detail='无线扫描异步刷新，稍后查询 network/wifi')
        if p=='/network/service/check':
            from service_guard import read_current_service
            stop=self.cancel if self.owner else threading.Event();ssid=await asyncio.to_thread(current_ssid)
            proof=await read_current_service(self.folder,stop,self.app.cfg.get('user',''))
            if proof and await asyncio.to_thread(current_ssid)==ssid:
                self.service=proof|dict(ssid=ssid,at=time.time());self.app.events.put(('service_observation',dict(self.service)))
                return self.service
            return dict(service=None,detail='当前会话未返回可确认信息，不猜测、不提交认证')
        if not self.control_valid():
            if session:self.require_control(session)
            await self.takeover({})
        self.require_control(session or None)
        if p=='/network/wifi/connect':
            if self.attempt_id is not None:raise ApiError(409,'attempt_active','先结束本轮认证再切换 WiFi')
            ssid=body.get('ssid');profile=body.get('profile') or ssid
            state=await asyncio.to_thread(wlan_snapshot,True)
            candidates=[n for n in state['networks'] if n['ssid']==ssid and n['profile']==profile and n['saved'] and n['available']]
            if len(candidates)!=1:raise ApiError(409,'wifi_unavailable','需要一个当前可用、已保存的 Windows 配置')
            if state['ssid']==ssid and state['profile']==profile:return dict(connected=True,ssid=ssid,changed=False)
            if time.monotonic()-self.wifi_cooldowns.get(profile,-1000)<300:raise ApiError(409,'wifi_cooldown','同一失败 WiFi 目标至少等待5分钟')
            self.wifi_cooldowns[profile]=time.monotonic();self.action('API 连接已保存 WiFi','开始',detail=ssid)
            await asyncio.to_thread(connect_profile,candidates[0])
            for _ in range(18):
                self.require_control(session);await asyncio.sleep(1);current=await asyncio.to_thread(wlan_snapshot)
                if current['ssid']==ssid and current['profile']==profile:
                    self.action('API 核实 WiFi','完成',detail=ssid);return dict(connected=True,ssid=ssid,changed=True)
            raise ApiError(409,'wifi_unconfirmed','18秒内未核实连接成功，不把其他 WiFi 当成目标')
        if p=='/network/dns/flush':return await asyncio.to_thread(flush_dns)
        if p in ('/proxy/tun','/proxy/tun/toggle'):
            temporary=body.get('temporary',True)
            if type(temporary) is not bool:raise ApiError(400,'invalid_temporary','temporary 必须为布尔值')
            if p.endswith('/toggle'):
                _,state=await asyncio.to_thread(self.tun.state);enabled=not bool(state.get('tun',{}).get('enable'))
            else:enabled=body.get('enabled')
            if type(enabled) is not bool:raise ApiError(400,'invalid_enabled','enabled 必须为布尔值')
            from proxy_guard import owned_call
            return await owned_call(lambda:self.tun.set(enabled,temporary))
        if p=='/settings/update':
            if self.attempt_id is not None:raise ApiError(409,'attempt_active','认证进行中不能修改账号设置')
            allowed={'user','password','service','wifi_list','prefer_wifi','auto_correct_service','autostart'}
            if set(body)-allowed:raise ApiError(400,'setting_forbidden','仅可更新文档列出的设置；登录限额不可修改')
            if 'service' in body and body['service'] not in SERVICES:raise ApiError(400,'invalid_service','运营商不受支持')
            for name in ('prefer_wifi','auto_correct_service','autostart'):
                if name in body and type(body[name]) is not bool:raise ApiError(400,'invalid_setting','开关使用布尔值')
            for name in ('user','password'):
                if name in body and (not isinstance(body[name],str) or len(body[name])>4096):raise ApiError(400,'invalid_setting','账号密码需要有效文本')
            if 'wifi_list' in body:
                if not isinstance(body['wifi_list'],list) or len(body['wifi_list'])>32 or any(not isinstance(w,dict) for w in body['wifi_list']):raise ApiError(400,'invalid_wifi_list','wifi_list 为最多32项的对象列表')
                body=dict(body,wifi_list=normalize_priorities(body['wifi_list']))
            return self.gui('settings',body)
        if p=='/screenshots':
            source=body.get('source','browser')
            if source=='browser':return await self.browser.screenshot()
            if source not in ('application','desktop'):raise ApiError(400,'invalid_source','source 为 browser/application/desktop')
            from PIL import ImageGrab
            import io
            if source=='application':
                hwnd=self.gui('window_handle')['hwnd'];image=await asyncio.to_thread(ImageGrab.grab,window=hwnd)
            else:image=await asyncio.to_thread(ImageGrab.grab,all_screens=True)
            buf=io.BytesIO();image.save(buf,format='PNG');return self.save_capture(buf.getvalue(),source)
        if p=='/auth/attempts/begin':
            result=await self.begin_attempt()
            try:await self.prepare_manual_tun()
            except BaseException:
                await self.finish_result(Result('proxy_error','手动接管的网络准备失败，停止本轮',True));raise
            return result
        if p=='/auth/attempts/finish':return await self.finish_attempt()
        if p=='/auth/reconnect':
            if self.attempt_id is not None:raise ApiError(409,'attempt_active','本轮正在进行，不能再启动自动流程')
            # A normal connection query must not spend a login reservation.
            state=await asyncio.to_thread(probe)
            if state.online:return dict(kind='already_online',detail='真实外网正常，未预留登录；需要纠正运营商时使用手动接管流程')
            await self.begin_attempt()
            try:result=await self.portal.run();return await self.finish_result(result)
            except BaseException:
                if self.attempt_id is not None:await self.finish_attempt(True)
                raise
        if p=='/browser/open':return await self.browser.open(body.get('url'))
        if p=='/browser/navigate':return await self.browser.navigate(body.get('url'))
        if p=='/browser/inspect':return await self.browser.inspect()
        if p=='/browser/action':return await self.browser.action(body)
        if p=='/browser/scripts/run':return await self.browser.script(body)
        if p=='/browser/login':return await self.browser.login()
        if p=='/browser/captcha/recognize':return await self.browser.captcha()
        if p=='/browser/select-service':return await self.browser.select_service()
        if p=='/browser/screenshot':return await self.browser.screenshot()
        if p=='/browser/show':await self.browser.checked_page().bring_to_front();return dict(visible=True)
        if p=='/browser/minimize':return await self.browser.minimize()
        if p=='/browser/close':
            if self.attempt_id is not None:return await self.finish_attempt(True)
            await self.browser.close();return dict(closed=True)
        raise ApiError(404,'not_found','接口不存在')
