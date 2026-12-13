"""One catalog drives dispatch validation, OpenAPI and the native API docs page."""
from safety import VERSION

class ApiError(Exception):
    def __init__(self,status,code,message):
        self.status,self.code,self.message=status,code,message
        super().__init__(message)

ROUTES=[]
def route(method,path,group,summary,body=None,session=False):
    ROUTES.append(dict(method=method,path='/api/v1'+path,group=group,summary=summary,
                       example=body or {},session=session))

for path,group,description in (
    ('/status','状态','版本、监控、当前 WiFi、运营商、网速、剩余配额和操作协调状态'),
    ('/statistics','状态','断连、重连、恢复及近一天/一周/一月统计'),
    ('/settings','设置','读取设置；只返回密码是否已配置，不返回密码'),
    ('/network/wifi','网络','已保存 WiFi、可用网络、信号与当前连接'),
    ('/network/proxy','Clash','Clash 控制能力、模式、TUN 与学校分流状态'),
    ('/network/service','网络','最近一次学校运营商核实结果'),
    ('/logs','历史','按 start/end、offline_only、kind、offset、limit 查询实时日志'),
    ('/outages','历史','查询完整断连区间，不补造监控关闭期间的断网'),
    ('/timeline','历史','查询事件时间轴；可用 attempts=true 显示每次尝试'),
    ('/attempts','历史','查询已预留的认证尝试及结果'),
    ('/artifacts','资料','列出实际存在的截图、错误日志、步骤日志和录屏'),
    ('/artifacts/{artifact_id}','资料','按资料 ID 下载；支持 Range 读取录屏，不接受任意文件路径'),
    ('/jobs','任务','最近 API 任务，支持 offset/limit'),
    ('/jobs/{job_id}','任务','查询异步任务的 pending/running/succeeded/failed/cancelled/interrupted 状态'),
    ('/browser/state','浏览器','缓存的浏览器状态；需要刷新时调用 browser/inspect'),
    ('/browser/scripts','浏览器','获取可直接执行的浏览器脚本及步骤格式'),
    ('/browser/scripts/source','浏览器','读取 portal、api_browser 或 api_client 的实现源码；query 参数 module 指定模块'),
    ('/openapi.json','文档','OpenAPI 3.1 文档，离线可读'),
    ('/capabilities','文档','全部接口、脚本动作与保护限制')):route('GET',path,group,description)

for path,group,description,body,session in (
    ('/monitor/start','监控','开始原有自动监控',{},False),
    ('/monitor/stop','监控','停止监控，并取消本轮操作期间后续认证',{},False),
    ('/window/show','界面','显示主界面',{},False),
    ('/window/hide','界面','收至托盘或最小化',{},False),
    ('/control/takeover','协调','兼容旧客户端的可选接口；调用其他操作时会自动协调，不需要先调用它',{'ttl_seconds':180},False),
    ('/control/heartbeat','协调','延长当前操作空闲期限；软件监测一直运行',{},True),
    ('/control/release','协调','停止本轮接口操作，关闭专用浏览器并恢复临时 TUN；所有接口继续可用',{},True),
    ('/network/probe','网络','执行原有真实外网检测，不提交账号',{},False),
    ('/network/wifi/refresh','网络','请求刷新 Windows 无线扫描缓存',{},False),
    ('/network/dns/flush','网络','清理本机 DNS 缓存，不修改 DNS 服务器配置',{},True),
    ('/network/wifi/connect','网络','连接指定已保存的 Windows 配置，核实 SSID，不消耗认证次数',{'ssid':'Xiaomi_422_5G'},True),
    ('/network/service/check','网络','只读查询学校运营商及账户匹配情况，不登录',{},False),
    ('/proxy/tun','Clash','设置 TUN；默认本轮结束恢复原状态，temporary=false 明确保留运行时状态',{'enabled':False,'temporary':True},True),
    ('/proxy/tun/toggle','Clash','读取实际状态后切换 TUN；同一 Idempotency-Key 不会反复切换',{'temporary':True},True),
    ('/settings/update','设置','更新运营商、WiFi 顺序、自动切换或账号配置；次数限制不可修改',{'service':'中国电信','prefer_wifi':True},True),
    ('/screenshots','资料','保存本机截图；source 为 browser、application 或 desktop，均原样保存在本机',{'source':'browser'},True),
    ('/auth/reconnect','认证','执行一轮原有认证流程；配额预留、离线 OCR、运营商纠正及录屏均生效',{},True),
    ('/auth/attempts/begin','认证','预留一次分步认证额度，启动录屏，准备本轮浏览器保护',{},True),
    ('/auth/attempts/finish','认证','根据真实外网及学校服务核实结果结束本轮，不接受客户端伪造成功',{},True),
    ('/auth/attempts/cancel','认证','停止本轮，保留次数、日志和录屏',{},True),
    ('/browser/open','浏览器','打开独立 Edge；未开始认证时仅允许读取，不提交登录',{'url':'https://auth1.ysu.edu.cn/eportal/redirect.jsp'},True),
    ('/browser/navigate','浏览器','导航到 HTTP/HTTPS 地址；不开放 file/javascript URL',{'url':'https://auth1.ysu.edu.cn/portal/'},True),
    ('/browser/inspect','浏览器','读取可见文字、表单、按钮、链接；密码值与会话参数不返回',{},True),
    ('/browser/action','浏览器','执行一个结构化动作；操作页面需要先预留认证额度',{'action':'click','selector':{'text':'更多','exact':True}},True),
    ('/browser/scripts/run','浏览器','执行内置脚本或最多 40 步的自定义动作；单任务最多 60 秒',{'script':'inspect'},True),
    ('/browser/login','浏览器','调用原有本地验证码与一次密码提交流程，本轮最多执行一次',{},True),
    ('/browser/captcha/recognize','浏览器','对当前验证码图片做本机离线识别；不上传图片，不确定时不猜测',{},True),
    ('/browser/select-service','浏览器','更多→选择服务→目标运营商→勾选记住本设备上网选择→确定，本轮一次',{},True),
    ('/browser/screenshot','浏览器','保存当前认证页面截图',{},True),
    ('/browser/show','浏览器','显示独立认证浏览器',{},True),
    ('/browser/minimize','浏览器','最小化独立认证浏览器',{},True),
    ('/browser/close','浏览器','关闭专用浏览器；未完成的尝试按取消保存',{},True),
    ('/jobs/{job_id}/cancel','任务','请求取消指定排队任务或正在执行的认证动作',{},False)):
    route('POST',path,group,description,body,session)

SCRIPTS={
    'inspect':dict(description='读取当前页面、可见控件与按钮',requires_attempt=False,steps=[{'action':'inspect'}]),
    'open_school':dict(description='打开学校固定入口，仅浏览时不提交认证',requires_attempt=False,
        steps=[{'action':'navigate','url':'https://auth1.ysu.edu.cn/eportal/redirect.jsp'},{'action':'inspect'}]),
    'school_login':dict(description='执行原有完整认证：一次密码提交、本地 OCR、服务确认与外网核实',requires_attempt=True,steps=[]),
    'select_service':dict(description='通过更多菜单纠正运营商并勾选记住选择，必须在已有尝试内执行',requires_attempt=True,steps=[]),
    'screenshot':dict(description='原样保存当前浏览器页面',requires_attempt=False,steps=[{'action':'screenshot'}])}
ACTIONS=('navigate','inspect','click','fill','press','check','select','wait','scroll','screenshot')

def openapi(base_url):
    paths={}
    for r in ROUTES:
        operation=dict(summary=r['summary'],tags=[r['group']],security=[],
            responses={'200':{'description':'查询结果'},'202':{'description':'异步任务已接收'},
                       '409':{'description':'重复请求参数不一致或当前状态不允许'}})
        params=[]
        for name in ('job_id','artifact_id'):
            if '{'+name+'}' in r['path']:params.append(dict(name=name,in_='path',required=True,schema={'type':'string'}))
        if r['method']=='POST':
            params.append(dict(name='Idempotency-Key',in_='header',required=True,schema={'type':'string'},description='每个新动作使用唯一值；网络重试复用同一值'))
            operation['requestBody']=dict(content={'application/json':{'schema':{'type':'object'},'example':r['example']}})
        if r['session']:params.append(dict(name='X-Control-Session',in_='header',required=False,schema={'type':'string'},description='兼容旧客户端；默认省略，服务端自动协调'))
        if params:operation['parameters']=[{('in' if k=='in_' else k):v for k,v in p.items()} for p in params]
        paths.setdefault(r['path'],{})[r['method'].lower()]=operation
    return dict(openapi='3.1.0',info={'title':'校园网自动重连本机 API','version':VERSION},servers=[{'url':base_url}],
        components={},paths=paths)

def docs_text(base_url='http://127.0.0.1:48763'):
    lines=[f'校园网自动重连 v{VERSION} · 本机 API 文档','',f'基础地址：{base_url}/api/v1',
        '本机免密，无需 Authorization；读取本机 data/api-connection.json 获取实际地址。',
        '所有 POST：Content-Type: application/json；Idempotency-Key: 每个新动作一个 UUID，重试复用原值。',
        'POST 返回 202 和 job.id；GET /jobs/{id} 轮询结果。直接调用所需接口，无需额外开关或会话编号。',
        '软件持续探测网络并记录通断。只对切换 WiFi、修改 TUN、提交认证自动排队，防止重复登录。',
        '短操作和完整认证结束后自动归还操作权；分步浏览器操作默认空闲 180 秒结束，可用 heartbeat 延长。',
        '认证与服务纠正共用最近 24 小时最多 5 次额度；每轮只提交一次密码，重启不清零。',
        '浏览器脚本使用结构化动作，不执行任意 Python/系统命令/JavaScript；页面读取有内置 inspect。',
        'GET 状态、只读查询、WiFi 切换不消耗认证次数；auth/attempts/begin 或 auth/reconnect 会先持久化预留一次额度。',
        'Idempotency-Key 是防重复执行的请求编号，不是访问密钥。X-Control-Session 和 control/takeover 仅为兼容旧客户端保留，默认无需使用。',
        '没有校园网登出、下线接口；通用浏览器动作也拦截下线按钮和对应后台请求。','']
    for group in dict.fromkeys(r['group'] for r in ROUTES):
        lines.extend([group,'─'*38])
        for r in ROUTES:
            if r['group']!=group:continue
            lines.extend([r['method']+' '+r['path']+('  [自动协调]' if r['session'] else ''),r['summary']])
            if r['method']=='POST':
                import json
                lines.append('请求体：'+json.dumps(r['example'],ensure_ascii=False))
            lines.append('')
    lines.extend(['浏览器自定义脚本格式','{"steps":[{"action":"click","selector":{"text":"更多","exact":true}},{"action":"inspect"}]}',
        'selector 支持 css、text、label、placeholder、role+name；默认必须唯一匹配，可显式给 index。',
        'fill 可传 value，或 credential="user"/"password" 将本机已保存凭据填入学校页面；凭据不通过 API 返回。',
        'check 使用 checked=true；select 使用 value；press 使用 key；wait 使用 milliseconds（最多 5000）或 selector。',
        '内置脚本：'+', '.join(SCRIPTS),'',
        '推荐顺序：status → network/probe → network/service/check；需要分步修复时 auth/attempts/begin → browser/open → 操作/脚本 → finish。',
        '也可直接 auth/reconnect，由原有流程执行一轮认证；联网正常时不提交登录，不消耗次数。',
        '分步操作用完后可 control/release 清理；它不关闭 API，不让校园网下线，不停止软件监测。','',
        'Python SDK 位于安装目录 source/api_client.py，可读取连接文件、提交任务和等待任务，无需手动申请操作权。'])
    return '\n'.join(lines)

def complete_guide(info=None):
    """The same complete document feeds clipboard, UI and the exported file."""
    import json
    import sys
    from api_client import EXAMPLE
    from pathlib import Path
    info=dict(info or {})
    base=info.get('base_url','http://127.0.0.1:48763')
    sdk=info.get('sdk',str((Path(sys.executable).parent/'source/api_client.py') if getattr(sys,'frozen',False) else Path(__file__).parent/'api_client.py'))
    return '\n'.join([
        f'# 校园网自动重连 v{VERSION} · 完整接口文档','',
        '用途：通过本机接口查询网络、检查日志和故障资料，并在需要时修复校园网连接。',
        '开始先查真实外网；正常联网时不要重复认证。保留所有诊断，失败时说明实际步骤与错误，不循环尝试。',
        '服务目标和 WiFi 优先级以 GET /settings 为准。运营商通过学校“我的运营商”核实，纠正时必须记住上网选择。',
        '验证码只用本机离线 OCR；遵守原有最多 5 次保护，不绕过次数或冷却，不触发校园网下线。','',
        '连接信息（本机免密）：',json.dumps(dict(base_url=base,api_base=base+'/api/v1',authentication='none',sdk=sdk),ensure_ascii=False,indent=2),'',
        '## 完整接口与调用约定','',docs_text(base),'',
        '## Python 示例','',f'SDK 路径：{sdk}','```python',
        'import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path('+repr(sdk)+').parent))',EXAMPLE,'```','',
        '## PowerShell 示例','```powershell',
        '$c = Get-Content "$env:USERPROFILE\\ysu_auto_net\\data\\api-connection.json" -Raw | ConvertFrom-Json',
        'Invoke-RestMethod "$($c.base_url)/api/v1/status"',
        '$h = @{"Idempotency-Key"=[guid]::NewGuid().ToString()}',
        '$r = Invoke-RestMethod "$($c.base_url)/api/v1/network/probe" -Method Post -Headers $h -ContentType "application/json" -Body "{}"',
        'Invoke-RestMethod "$($c.base_url)/api/v1/jobs/$($r.job.id)"','```','',
        '## 浏览器内置脚本与完整步骤格式','```json',json.dumps(SCRIPTS,ensure_ascii=False,indent=2),'```','',
        '所有接口都默认可调用；结束一轮操作只是清理该轮浏览器和临时 TUN，不会关闭接口。'])
