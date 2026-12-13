"""Isolated protocol smoke test, never connects WiFi or sends school credentials."""
import json
from pathlib import Path
import queue
import tempfile
import threading
from api_runtime import ApiController
from api_client import Client,ApiClientError
from safety import Ledger

class FakeApp:
    def __init__(self,folder,credentials=False):
        self.folder=Path(folder);self.folder.mkdir(parents=True,exist_ok=True)
        self.cfg=dict(user='api-fixture' if credentials else '',password='fixture-only' if credentials else '',service='中国电信',
            wifi_list=[dict(ssid='Xiaomi_422_5G',profile='Xiaomi_422_5G')],prefer_wifi=True,monitor_enabled=False,autostart=False)
        self.ledger=Ledger(self.folder/'safety.db',self.cfg['user']);self.events=queue.Queue();self.telemetry=None
        self.network_snapshot={};self.service_observation=None;self.offline=False;self.closing=False;self.monitor=False;self.api_handoff=False
        self.gui_calls=[];self.api=None;self.done=threading.Event();self.pump=threading.Thread(target=self.dispatch,daemon=True);self.pump.start()
    def busy(self):return self.monitor
    def log(self,text,kind='api',**kw):self.ledger.add_event(text,kind,self.offline);return True
    def dispatch(self):
        while not self.done.is_set():
            try:item=self.events.get(timeout=.1)
            except queue.Empty:continue
            if item[0]!='api_call':continue
            call=item[1]
            if call.get('cancelled'):call['ready'].set();continue
            op=call['op'];p=call['params'];self.gui_calls.append(op)
            if op=='cooperate_begin':self.api_handoff=True
            elif op=='cooperate_end':
                self.api_handoff=False
                if p.get('resume') and self.cfg.get('monitor_enabled'):self.monitor=True
            elif op=='start':self.cfg['monitor_enabled']=True;self.monitor=True
            elif op=='stop':self.cfg['monitor_enabled']=False;self.monitor=False
            elif op=='settings':
                self.cfg=dict(self.cfg,**p);call['result']=self.api.public_settings()
            call.setdefault('result',dict(completed=True));call['ready'].set()
    def close(self):self.done.set();self.pump.join(1)

def run(output):
    import urllib.request,urllib.error
    result={}
    with tempfile.TemporaryDirectory(prefix='ysu-api-smoke-') as tmp:
        app=FakeApp(tmp);api=ApiController(app,port=0);app.api=api
        try:
            api.start();client=Client(Path(tmp)/'api-connection.json')
            result['status_version']=client.get('/status')['version']
            result['route_count']=len(client.get('/capabilities')['routes'])
            result['openapi_version']=client.get('/openapi.json')['openapi']
            with urllib.request.urlopen(api.base_url+'/api/v1/status',timeout=5) as response:
                result['keyless_local_access']=response.status==200
            info=json.loads((Path(tmp)/'api-connection.json').read_text('utf-8'))
            result['no_access_key']=info.get('authentication')=='none' and 'token' not in info and not (Path(tmp)/'api-auth.dat').exists()
            app.cfg['monitor_enabled']=True;app.monitor=True
            job=client.post('/auth/attempts/begin')
            try:client.wait(job)
            except ApiClientError:result['missing_credentials_blocked']=app.ledger.status()['used']==0
            result['automatic_coordination']='cooperate_begin' in app.gui_calls and 'pause' not in app.gui_calls
            result['software_monitor_kept_running']=app.monitor
            result['idle_stop_is_clear']=not api.request_cancel()['requested']
            result['released']=not api.control_valid();result['auth_attempts']=app.ledger.status()['used']
        finally:
            api.request_shutdown()
            if api.thread:api.thread.join(20)
            app.close();result['clean_shutdown']=api.closed.is_set()
        assert result['keyless_local_access'] and result['no_access_key'] and result['automatic_coordination'] and result['software_monitor_kept_running'] and result['released'] and result['clean_shutdown']
        assert result['auth_attempts']==0
    Path(output).write_text(json.dumps(result,ensure_ascii=False,indent=2),'utf-8')
    return result
