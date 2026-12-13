"""Ordered saved-network editor; edits stay pending until Save settings."""
import tkinter as tk
from tkinter import ttk
import customtkinter as ctk
from network_status import normalize_priorities

class WifiSettings:
    def __init__(self,app,parent):
        from ui import label,button,card,MUTED,BLUE,INK,LINE,FONT
        self.app=app;self.items=normalize_priorities(app.cfg.get('wifi_list',[]));self.snapshot={};self.choices={}
        frame=card(parent);frame.pack(fill='x',pady=(0,16))
        label(frame,'WiFi 连接优先级',15,True).pack(anchor='w',padx=24,pady=(20,4))
        label(frame,'从上到下依次选择；只使用 Windows 已保存的网络，不读取 WiFi 密码。',11,color=MUTED,
              wraplength=620,justify='left').pack(anchor='w',padx=24,pady=(0,14))
        self.hint=tk.StringVar(value='正在读取已保存的网络…')
        label(frame,textvariable=self.hint,size=11,color=BLUE,wraplength=650,justify='left').pack(anchor='w',padx=24,pady=(0,10))
        inside=tk.Frame(frame,bg='white');inside.pack(fill='x',padx=24)
        self.tree=ttk.Treeview(inside,columns=('order','ssid','state'),show='headings',height=4,style='Campus.Treeview',selectmode='browse')
        for key,title,width in (('order','优先级',70),('ssid','WiFi 名称',280),('state','当前状态',190)):
            self.tree.heading(key,text=title);self.tree.column(key,width=width,minwidth=50,anchor='w')
        self.tree.pack(fill='x')
        bar=ctk.CTkFrame(frame,fg_color='transparent');bar.pack(fill='x',padx=24,pady=10)
        button(bar,'上移 ↑',lambda:self.move(-1),width=85).pack(side='left')
        button(bar,'下移 ↓',lambda:self.move(1),width=85).pack(side='left',padx=8)
        button(bar,'移除',self.remove,width=75).pack(side='left')
        button(bar,'刷新网络',self.refresh,width=100).pack(side='right')
        add=ctk.CTkFrame(frame,fg_color='transparent');add.pack(fill='x',padx=24,pady=(0,14))
        self.choice=tk.StringVar(value='正在读取…')
        self.menu=ctk.CTkOptionMenu(add,variable=self.choice,values=['正在读取…'],height=38,fg_color='#F8FAFD',
            button_color='#E8EEF9',text_color=INK,dropdown_fg_color='white',dropdown_text_color=INK,dynamic_resizing=False)
        self.menu.pack(side='left',fill='x',expand=True)
        button(add,'加入优先列表',self.add,width=125).pack(side='right',padx=(10,0))
        app.prefer_wifi=tk.BooleanVar(value=app.cfg.get('prefer_wifi',True))
        ctk.CTkSwitch(frame,text='首选网络出现时自动切换',variable=app.prefer_wifi,progress_color=BLUE,
            text_color=INK,font=(FONT,12)).pack(anchor='w',padx=24,pady=(0,8))
        label(frame,'未连接时按顺序恢复。同一次断网只主动试一次备用 WiFi，备用连上后保持连接。\nWiFi 切换和只读复查不消耗校园网登录次数。',10,color=MUTED,
            wraplength=650,justify='left').pack(anchor='w',padx=24,pady=(0,18))
        self.render()
    def get(self):return normalize_priorities(self.items)
    def selected(self):
        selected=self.tree.selection()
        return int(selected[0]) if selected else None
    def render(self,selected=None):
        old=self.selected() if selected is None else selected
        self.tree.delete(*self.tree.get_children())
        networks=self.snapshot.get('networks',[])
        for i,item in enumerate(self.items):
            matches=[n for n in networks if n['ssid']==item['ssid'] and n['profile']==item['profile'] and n['saved']]
            available=any(n['available'] for n in matches)
            state='已连接' if self.snapshot.get('ssid')==item['ssid'] else ('可连接' if available else '当前未发现' if matches else '未读取到保存配置')
            self.tree.insert('','end',iid=str(i),values=('首选' if i==0 else str(i+1),item['ssid'],state))
        if self.items and old is not None:
            key=str(max(0,min(old,len(self.items)-1)));self.tree.selection_set(key);self.tree.see(key)
    def update(self,snapshot):
        self.snapshot=snapshot;self.render()
        ssid=snapshot.get('ssid') or ('有线网络' if snapshot.get('adapter') else '未连接 WiFi')
        self.hint.set(snapshot.get('error') or '当前连接：'+ssid+'  ·  优先列表修改后请保存设置')
        choices={}
        for n in snapshot.get('networks',[]):
            if not n['saved']:continue
            name=n['ssid']+('  ·  可连接' if n['available'] else '  ·  当前未发现')
            choices[name]=n
        self.choices=choices
        values=list(choices) or ['未读取到保存的网络']
        if self.menu.cget('values')!=values:self.menu.configure(values=values)
        if self.choice.get() not in values:self.choice.set(values[0])
    def refresh(self):
        if getattr(self.app,'telemetry',None):self.app.telemetry.request_refresh()
        self.hint.set('正在刷新 Windows 已保存网络与无线扫描结果…')
    def add(self):
        item=self.choices.get(self.choice.get())
        if not item:return
        entry=dict(ssid=item['ssid'],profile=item['profile'])
        if entry not in self.items:self.items.append(entry)
        self.render(self.items.index(entry))
    def move(self,delta):
        i=self.selected()
        if i is None or not 0<=i+delta<len(self.items):return
        self.items[i],self.items[i+delta]=self.items[i+delta],self.items[i];self.render(i+delta)
    def remove(self):
        i=self.selected()
        if i is not None:self.items.pop(i);self.render(i)
