"""Dependency-free local SDK. Operations coordinate automatically."""
from contextlib import contextmanager
import json
from pathlib import Path
import time
from urllib.parse import urlparse
import urllib.request
import urllib.error
import uuid

class ApiClientError(RuntimeError):pass

class Client:
    def __init__(self,connection_file=None):
        self.connection_file=Path(connection_file or Path.home()/'ysu_auto_net/data/api-connection.json')
        self.session=None;self.last_heartbeat=0
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def connection(self):
        info=json.loads(self.connection_file.read_text('utf-8'))
        u=urlparse(info['base_url'])
        if u.scheme!='http' or u.hostname!='127.0.0.1' or u.username or u.password or not u.port:
            raise ApiClientError('连接文件必须指向本机 127.0.0.1 HTTP 地址')
        return info
    def request(self,method,path,body=None,request_id=None):
        info=self.connection();headers={}
        data=None
        if method=='POST':
            headers.update({'Content-Type':'application/json','Idempotency-Key':request_id or uuid.uuid4().hex})
            if self.session:headers['X-Control-Session']=self.session
            data=json.dumps(body or {},ensure_ascii=False).encode('utf-8')
        request=urllib.request.Request(info['base_url']+'/api/v1'+path,data=data,headers=headers,method=method)
        try:
            with self.opener.open(request,timeout=12) as response:result=json.load(response)
        except urllib.error.HTTPError as exc:
            try:message=json.load(exc).get('error',{}).get('message','HTTP '+str(exc.code))
            except Exception:message='HTTP '+str(exc.code)
            raise ApiClientError(message) from None
        if not result.get('ok'):raise ApiClientError(result.get('error',{}).get('message','API 请求失败'))
        return result.get('job') if method=='POST' else result.get('data')
    def get(self,path):return self.request('GET',path)
    def post(self,path,body=None,request_id=None):return self.request('POST',path,body,request_id)
    def wait(self,job,timeout=150):
        ident=job['id'] if isinstance(job,dict) else job;end=time.monotonic()+timeout
        while time.monotonic()<end:
            state=self.get('/jobs/'+ident)
            if state['state']=='succeeded':return state.get('result')
            if state['state'] in ('failed','cancelled','interrupted'):
                error=state.get('error') or {};raise ApiClientError(error.get('code','job_error')+'：'+error.get('message','任务未完成'))
            if self.session and time.monotonic()-self.last_heartbeat>45:
                self.post('/control/heartbeat');self.last_heartbeat=time.monotonic()
            time.sleep(.3)
        raise ApiClientError('任务仍在执行，请用同一 job id 查询；不要重新发起认证')
    def run(self,path,body=None,request_id=None,timeout=150):return self.wait(self.post(path,body,request_id),timeout)
    @contextmanager
    def control(self,ttl_seconds=180):
        lease=self.run('/control/takeover',{'ttl_seconds':ttl_seconds})
        self.session=lease['session_id'];self.last_heartbeat=time.monotonic()
        try:yield self
        finally:
            try:
                current=self.get('/status').get('control',{})
                if current.get('active') and current.get('session_id')==self.session:self.run('/control/release',timeout=45)
            finally:self.session=None
    def download(self,artifact_id,destination):
        info=self.connection()
        request=urllib.request.Request(info['base_url']+'/api/v1/artifacts/'+artifact_id)
        with self.opener.open(request,timeout=20) as response,Path(destination).open('wb') as out:
            while block:=response.read(65536):out.write(block)

EXAMPLE='''from api_client import Client

api = Client()  # 读取本机 data/api-connection.json，无需访问密钥
print(api.get('/status'))
print(api.run('/network/probe'))
print(api.run('/network/service/check'))

# 确实需要恢复时直接调用；正常联网时不会重复认证或消耗次数
result = api.run('/auth/reconnect', timeout=180)
print(result)

# 如需分步操作，先预留一次认证额度；不用 takeover 或手动切换模式：
# try:
#     api.run('/auth/attempts/begin')
#     api.run('/browser/open')
#     page = api.run('/browser/inspect')
#     print(page)
#     api.run('/browser/scripts/run', {'script': 'school_login'})
#     # 或逐步 action、login、select-service，随后 auth/attempts/finish
#     # select-service 会检查“记住本设备的上网选择”及请求标记
# finally:
#     api.run('/control/release')  # 清理本轮资源；接口和软件监测继续可用
'''

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description='校园网 v3.7 本机 API；默认只查询状态')
    parser.add_argument('--connection');parser.add_argument('--reconnect',action='store_true');parser.add_argument('--example',action='store_true')
    args=parser.parse_args()
    if args.example:print(EXAMPLE)
    else:
        client=Client(args.connection)
        if args.reconnect:
            result=client.run('/auth/reconnect',timeout=180)
        else:result=client.get('/status')
        print(json.dumps(result,ensure_ascii=False,indent=2))
