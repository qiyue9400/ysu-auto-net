"""Native docs: no external server, CDN, webview or internet is required."""
import json
import tkinter as tk
import customtkinter as ctk
from api_schema import complete_guide,ROUTES

class ApiPanel:
    def __init__(self,app,parent):
        from ui import card,label,button,FONT,BLUE,MUTED
        self.app=app
        info=card(parent);info.pack(fill='x',pady=(0,12))
        self.address=tk.StringVar(value='http://127.0.0.1:48763/api/v1')
        self.status=tk.StringVar(value='API 正在初始化')
        label(info,'本机接口',16,True).pack(anchor='w',padx=20,pady=(15,4))
        label(info,textvariable=self.address,size=15,bold=True,color=BLUE).pack(anchor='w',padx=20)
        label(info,textvariable=self.status,size=10,color=MUTED,wraplength=680,justify='left').pack(anchor='w',padx=20,pady=(5,10))
        bar=ctk.CTkFrame(info,fg_color='transparent');bar.pack(fill='x',padx=20,pady=(0,15))
        button(bar,'复制完整接口文档',self.copy_connection,True,width=155).pack(side='left')
        button(bar,'复制地址',self.copy_address,width=100).pack(side='left',padx=8)
        self.stop_button=button(bar,'当前无操作',self.release,width=145,state='disabled')
        self.stop_button.pack(side='right')
        self.notice=tk.StringVar(value='接口默认可调用，软件持续监测；下方完整文档可一次复制，无需手动切换模式。')
        label(parent,textvariable=self.notice,size=10,color=MUTED,wraplength=720,justify='left').pack(anchor='w',pady=(0,8))
        document=card(parent);document.pack(fill='both',expand=True)
        label(document,'完整接口文档与示例',14,True).pack(anchor='w',padx=18,pady=(14,5))
        self.text=ctk.CTkTextbox(document,fg_color='white',font=('Microsoft YaHei UI',12),wrap='word',text_color='#42516C')
        self.text.pack(fill='both',expand=True,padx=12,pady=(0,12))
        self.last_base='';self.last_sdk='';self.stopping=False
        self.write(complete_guide())
    def write(self,value):
        text=self.text;text.configure(state='normal');text.delete('1.0','end');text.insert('end',value);text.configure(state='disabled')
    def connection_info(self):
        api=getattr(self.app,'api',None)
        path=self.app.folder/'api-connection.json'
        if path.exists():return json.loads(path.read_text('utf-8'))
        return dict(base_url=api.base_url if api and api.base_url else 'http://127.0.0.1:48763')
    def refresh(self):
        api=getattr(self.app,'api',None)
        if not api:
            self.status.set('隔离界面自检未启动 API' if self.app.smoke else 'API 未启动；查看日志中心的 API 记录');return
        if api.error or api.closed.is_set():self.status.set('API 未启动或已停止：'+(api.error or '执行线程已关闭'));return
        self.address.set(api.base_url+'/api/v1')
        owner=api.control_status()
        busy=owner.get('busy',owner['active']);stopping=owner.get('phase')=='stopping'
        self.stop_button.configure(text='正在停止…' if stopping else '停止本轮操作' if busy else '当前无操作',state='normal' if busy and not stopping else 'disabled')
        self.status.set(f'已启用 · {len(ROUTES)} 个接口 · 自动协调 · '+('本轮操作正在停止' if stopping else '接口操作进行中，监测继续' if busy else '随时可调用')+'\n连接文件：'+str(self.app.folder/'api-connection.json'))
        if self.stopping and not busy:self.notice.set('本轮操作已停止；接口保持可用，监测设置保持不变。');self.stopping=False
        info=self.connection_info();sdk=info.get('sdk','')
        if (self.last_base,self.last_sdk)!=(api.base_url,sdk):self.write(complete_guide(info));self.last_base=api.base_url;self.last_sdk=sdk
    def copy_connection(self):
        content=complete_guide(self.connection_info())
        self.app.root.clipboard_clear();self.app.root.clipboard_append(content)
        self.notice.set(f'已一次复制完整文档（{len(content):,} 字符）：连接信息、全部接口、调用流程、代码示例和浏览器脚本。')
    def copy_address(self):
        api=getattr(self.app,'api',None)
        if not api:self.notice.set('API 未启动');return
        self.app.root.clipboard_clear();self.app.root.clipboard_append(api.base_url+'/api/v1');self.notice.set('已复制本机接口地址。')
    def release(self):
        api=getattr(self.app,'api',None)
        if not api:self.notice.set('接口服务尚未运行，当前没有接口操作可停止。');return
        result=api.request_cancel(resume=bool(self.app.cfg.get('monitor_enabled',True)))
        self.stopping=result['requested'];self.notice.set(result['detail']);self.refresh()
