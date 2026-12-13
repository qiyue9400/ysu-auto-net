"""Keyless loopback HTTP transport with persistent idempotent jobs."""
import hashlib
import json
import mimetypes
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs
import uuid
from contextlib import contextmanager
from api_schema import ApiError,ROUTES
from diagnostics import durable_write

DEFAULT_PORT=48763
MAX_BODY=262144

def restrict_file(path):
    """Connection material belongs to this Windows user, SYSTEM and admins."""
    import os
    if os.name!='nt':return
    import ctypes as c
    from ctypes import wintypes as w
    api=c.WinDLL('advapi32',use_last_error=True);kernel=c.WinDLL('kernel32')
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes=(w.LPCWSTR,w.DWORD,c.POINTER(c.c_void_p),c.c_void_p)
    api.SetFileSecurityW.argtypes=(w.LPCWSTR,w.DWORD,c.c_void_p)
    kernel.LocalFree.argtypes=(c.c_void_p,)
    descriptor=c.c_void_p()
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW('D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)',1,c.byref(descriptor),None):
        raise OSError(c.get_last_error(),'API 文件权限无法初始化')
    try:
        if not api.SetFileSecurityW(str(path),0x80000004,descriptor):raise OSError(c.get_last_error(),'API 文件权限无法保存')
    finally:kernel.LocalFree(descriptor)

class JobStore:
    def __init__(self,path):
        self.path=Path(path);self.lock=threading.Lock()
        with self.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,route TEXT NOT NULL,
              state TEXT NOT NULL,created REAL NOT NULL,updated REAL NOT NULL,result TEXT,error TEXT);
              CREATE TABLE IF NOT EXISTS requests(key TEXT PRIMARY KEY,route TEXT NOT NULL,digest TEXT NOT NULL,job_id TEXT NOT NULL);''')
            db.execute("UPDATE jobs SET state='interrupted',updated=?,error=? WHERE state IN ('pending','running')",
                (time.time(),json.dumps(dict(code='process_interrupted',message='上次进程结束；不会自动重放任务，请先查询当前实际状态'),ensure_ascii=False)))
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=8);db.execute('PRAGMA synchronous=FULL')
        try:
            with db:yield db
        finally:db.close()
    def create(self,route,body,key):
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{8,120}',key):
            raise ApiError(400,'idempotency_required','所有 POST 必须提供 8~120 字符的 Idempotency-Key')
        digest=hashlib.sha256(json.dumps(body,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
        with self.lock,self.db() as db:
            prior=db.execute('SELECT route,digest,job_id FROM requests WHERE key=?',(key,)).fetchone()
            if prior:
                if prior[:2]!=(route,digest):raise ApiError(409,'idempotency_conflict','同一 Idempotency-Key 对应的路径或参数不同')
                return prior[2],False
            ident=uuid.uuid4().hex;now=time.time()
            db.execute('INSERT INTO jobs(id,route,state,created,updated) VALUES(?,?,?,?,?)',(ident,route,'pending',now,now))
            db.execute('INSERT INTO requests VALUES(?,?,?,?)',(key,route,digest,ident))
            return ident,True
    def update(self,ident,state,result=None,error=None):
        result_json=json.dumps(result,ensure_ascii=False) if result is not None else None
        error_json=json.dumps(error,ensure_ascii=False) if error else None
        with self.db() as db:db.execute('UPDATE jobs SET state=?,updated=?,result=?,error=? WHERE id=?',(state,time.time(),result_json,error_json,ident))
    def get(self,ident):
        with self.db() as db:row=db.execute('SELECT id,route,state,created,updated,result,error FROM jobs WHERE id=?',(ident,)).fetchone()
        if not row:raise ApiError(404,'job_not_found','未找到这个任务')
        return dict(id=row[0],route=row[1],state=row[2],created_at=row[3],updated_at=row[4],
                    result=json.loads(row[5]) if row[5] else None,error=json.loads(row[6]) if row[6] else None)
    def recent(self,limit=50,offset=0):
        with self.db() as db:ids=[r[0] for r in db.execute('SELECT id FROM jobs ORDER BY created DESC LIMIT ? OFFSET ?',(limit,offset))]
        return [self.get(i) for i in ids]

class LocalServer(ThreadingHTTPServer):
    daemon_threads=True;allow_reuse_address=False;block_on_close=False
    def server_bind(self):
        if hasattr(socket,'SO_EXCLUSIVEADDRUSE'):self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        super().server_bind()

class Handler(BaseHTTPRequestHandler):
    server_version='YSUAutoNetLocal/1';sys_version='';protocol_version='HTTP/1.1'
    def setup(self):super().setup();self.connection.settimeout(8)
    def log_message(self,*args):pass  # Raw URLs and request bodies never enter access logs.
    def do_GET(self):self.handle_api(False)
    def do_POST(self):self.handle_api(True)
    def do_OPTIONS(self):self.reply(403,dict(ok=False,error={'code':'origin_forbidden','message':'浏览器跨站请求不开放'}))
    def handle_api(self,post):
        try:
            c=self.server.controller
            if self.headers.get('Host') not in (f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}'):
                raise ApiError(403,'host_forbidden','Host 不匹配本机 API 地址')
            if self.headers.get('Origin') or self.headers.get('Sec-Fetch-Site') in ('cross-site','same-site'):
                raise ApiError(403,'origin_forbidden','不开放浏览器跨站调用')
            u=urlsplit(self.path)
            if u.scheme or u.netloc or '%' in u.path or '\\' in u.path or '..' in u.path:
                raise ApiError(400,'invalid_path','无效接口路径')
            query=parse_qs(u.query)
            route=c.match_route('POST' if post else 'GET',u.path)
            if not route:raise ApiError(404,'not_found','接口不存在，请查询 capabilities')
            if post:
                if self.headers.get('Transfer-Encoding'):raise ApiError(400,'invalid_encoding','不支持分块请求体')
                if self.headers.get_content_type()!='application/json':raise ApiError(415,'json_required','POST 使用 application/json')
                try:length=int(self.headers.get('Content-Length','0'))
                except ValueError:raise ApiError(400,'invalid_length','无效 Content-Length')
                if not 0<=length<=MAX_BODY:raise ApiError(413,'body_too_large','请求体超过 256 KB')
                raw=self.rfile.read(length)
                if len(raw)!=length:raise ApiError(400,'incomplete_body','请求体未接收完整')
                try:body=json.loads(raw or b'{}')
                except (ValueError,UnicodeDecodeError):raise ApiError(400,'invalid_json','请求体不是有效 JSON')
                if not isinstance(body,dict):raise ApiError(400,'object_required','请求体应为 JSON 对象')
                key=self.headers.get('Idempotency-Key','')
                result=c.submit(u.path,body,key,self.headers.get('X-Control-Session',''))
                self.reply(202,dict(ok=True,job=result));return
            if u.path.startswith('/api/v1/artifacts/'):
                path=c.artifact_path(u.path.rsplit('/',1)[1]);self.file_reply(path);return
            result=c.read(u.path,query)
            self.reply(200,dict(ok=True,data=result))
        except ApiError as exc:self.reply(exc.status,dict(ok=False,error=dict(code=exc.code,message=exc.message)))
        except (BrokenPipeError,ConnectionResetError,TimeoutError):pass
        except Exception:
            self.reply(500,dict(ok=False,error=dict(code='internal_error',message='接口暂时失败，查看本机 API 任务或错误日志')))
    def reply(self,status,payload):
        try:
            data=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode('utf-8')
            self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff');self.send_header('Connection','close');self.end_headers();self.wfile.write(data)
            self.close_connection=True
        except (OSError,ValueError):pass
    def file_reply(self,path):
        size=path.stat().st_size;start,end=0,max(0,size-1);status=200
        requested=self.headers.get('Range')
        if requested:
            match=re.fullmatch(r'bytes=(\d+)-(\d*)',requested)
            if not match:raise ApiError(416,'invalid_range','仅支持 bytes=start-end 范围')
            start=int(match[1]);end=min(int(match[2]) if match[2] else end,end)
            if start>end or start>=size:raise ApiError(416,'invalid_range','读取范围超过文件长度')
            status=206
        length=(end-start+1) if size else 0
        self.send_response(status);self.send_header('Content-Type',mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
        self.send_header('Content-Length',str(length));self.send_header('Cache-Control','no-store');self.send_header('Accept-Ranges','bytes')
        self.send_header('Content-Disposition','attachment');self.send_header('X-Content-Type-Options','nosniff')
        if status==206:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
        self.send_header('Connection','close');self.end_headers();self.close_connection=True
        with path.open('rb') as stream:
            stream.seek(start)
            while length:
                block=stream.read(min(length,65536))
                if not block:break
                self.wfile.write(block);length-=len(block)

def start_http(controller,port=DEFAULT_PORT):
    server=LocalServer(('127.0.0.1',port),Handler);server.controller=controller
    controller.base_url=f'http://127.0.0.1:{server.server_port}'
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.2},name='local-api-http',daemon=True)
    thread.start();return server,thread
