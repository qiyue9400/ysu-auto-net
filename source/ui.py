"""Modern sidebar shell. Networking and durable counters remain in app/safety."""
from datetime import datetime
import os
from pathlib import Path
import tkinter as tk
from tkinter import ttk
import webbrowser
import customtkinter as ctk

from network import PORTAL
from safety import VERSION

BG = "#F3F6FB"
INK = "#18243B"
MUTED = "#7B879B"
BLUE = "#3867F4"
LINE = "#E8EDF5"
FONT = "Microsoft YaHei UI"


def label(master,text="",size=13,bold=False,color=INK,**kwargs):
    return ctk.CTkLabel(master,text=text,font=(FONT,size,"bold" if bold else "normal"),
                        text_color=color,anchor="w",**kwargs)


def card(master,**kwargs):
    return ctk.CTkFrame(master,fg_color="white",corner_radius=16,
                        border_width=1,border_color=LINE,**kwargs)


def button(master,text,command,primary=False,**kwargs):
    return ctk.CTkButton(master,text=text,command=command,height=38,corner_radius=9,
        fg_color=BLUE if primary else "white",hover_color="#2B56DB" if primary else "#F1F5FE",
        text_color="white" if primary else "#42516C",border_width=0 if primary else 1,
        border_color=LINE,font=(FONT,12,"bold"),**kwargs)


def build_ui(a):
    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("blue")
    a.root.configure(bg=BG)
    width=min(1280,a.root.winfo_screenwidth()-70)
    height=min(870,a.root.winfo_screenheight()-90)
    a.root.geometry(f"{width}x{height}")
    a.root.minsize(min(1080,width),min(720,height))
    a.status=tk.StringVar(value="正在读取网络状态")
    a.quota=tk.StringVar(value="")
    a.stats=tk.StringVar(value="")
    a.period_stats=tk.StringVar(value="")
    a.coverage_tip=tk.StringVar(value="正在读取现存记录")
    a.home_last_event=tk.StringVar(value="暂无断连记录")
    a.badge_text=tk.StringVar(value="准备就绪")
    a.health_text=tk.StringVar(value='实时记录 · 每 5 秒保存程序心跳')

    sidebar=ctk.CTkFrame(a.root,width=220,corner_radius=0,fg_color="#111D34")
    sidebar.pack(side="left",fill="y");sidebar.pack_propagate(False)
    brand=ctk.CTkFrame(sidebar,fg_color="transparent")
    brand.pack(fill="x",padx=22,pady=(22,20))
    logo=ctk.CTkFrame(brand,width=44,height=44,corner_radius=13,fg_color=BLUE)
    logo.pack(side="left");logo.pack_propagate(False)
    ctk.CTkLabel(logo,text="N",font=("Segoe UI",25,"bold"),text_color="white").pack(expand=True)
    brandtext=ctk.CTkFrame(brand,fg_color="transparent");brandtext.pack(side="left",padx=12)
    label(brandtext,"校园网助手",17,True,"#F8FAFF").pack(anchor="w")
    label(brandtext,f"v{VERSION} · 网络连接管理",10,color="#8293B0").pack(anchor="w")
    label(sidebar,"工作空间",10,color="#647895").pack(anchor="w",padx=26,pady=(0,12))

    body=ctk.CTkFrame(a.root,fg_color=BG,corner_radius=0)
    body.pack(side="right",fill="both",expand=True)
    header=ctk.CTkFrame(body,fg_color="transparent")
    header.pack(fill="x",padx=30,pady=(25,20))
    heading=ctk.CTkFrame(header,fg_color="transparent");heading.pack(side="left")
    a.page_title=label(heading,"首页总览",26,True);a.page_title.pack(anchor="w")
    a.page_subtitle=label(heading,"连接状态、断连统计与最近活动",12,color=MUTED)
    a.page_subtitle.pack(anchor="w",pady=(4,0))
    a.badge=ctk.CTkLabel(header,textvariable=a.badge_text,width=100,height=32,
                         fg_color="#E7F4EC",text_color="#258654",corner_radius=16,font=(FONT,11,"bold"))
    a.badge.pack(side="right",pady=6)
    pages=ctk.CTkFrame(body,fg_color="transparent")
    pages.pack(fill="both",expand=True,padx=30,pady=(0,24))
    a.views={};a.nav_buttons={}
    metadata={
        "home":("首页总览","连接状态、断连统计与最近活动"),
        "outages":("断连记录","按一次完整断网计数，持续多久都只记录一次"),
        "axis":("事件时间轴","断网、恢复、重连与监控关闭期间，一目了然"),
        "logs":("日志中心","保留旧版记录，按日期与网络状态快速查询"),
        "evidence":("断连资料","选择一次断连，查看逐步动作、截图、错误日志和重连录屏"),
        "settings":("账号与设置","本机保存账号，统一管理网络和开机启动"),
        "api":("API 文档","本机接口、调用示例与浏览器脚本 · 一次复制完整文档")}
    for key in metadata:
        a.views[key]=ctk.CTkFrame(pages,fg_color="transparent")
    def show(key):
        if getattr(a,'current_view','')=='evidence' and key!='evidence':a.evidence_panel.stop()
        for name,view in a.views.items():
            view.pack_forget()
            a.nav_buttons[name].configure(fg_color="#293C62" if name==key else "transparent",
                                          text_color="#FFFFFF" if name==key else "#A7B6D0")
        a.views[key].pack(fill="both",expand=True)
        a.page_title.configure(text=metadata[key][0]);a.page_subtitle.configure(text=metadata[key][1])
        if key=="logs":a.refresh_logs(quiet=True)
        elif key=='evidence':a.evidence_panel.refresh()
        elif key=="outages":a.refresh_timeline()
        elif key=='api':a.api_panel.refresh()
        a.current_view=key
        if key=="axis":a.root.after(30,lambda:a.refresh_axis(reset=True))
    a.show_view=show
    for key,icon in (("home","▦"),("outages","≋"),("axis","◷"),("logs","▤"),("evidence","▧"),("settings","⚙"),("api","⌘")):
        nav=ctk.CTkButton(sidebar,text=f"{icon}    {metadata[key][0]}",height=32,anchor="w",
            corner_radius=10,fg_color="transparent",hover_color="#233453",text_color="#A7B6D0",
            font=(FONT,13,"bold"),border_spacing=18,command=lambda name=key:show(name))
        nav.pack(fill="x",padx=14,pady=3);a.nav_buttons[key]=nav
    bottom=ctk.CTkFrame(sidebar,fg_color="transparent")
    bottom.pack(side="bottom",fill="x",padx=18,pady=(12,14))
    local=ctk.CTkFrame(bottom,fg_color="#1B2B48",corner_radius=12)
    local.pack(fill="x",pady=(0,14))
    label(local,"●  本地离线识别",11,True,"#97D6BA").pack(anchor="w",padx=14,pady=(12,2))
    label(local,"自动尝试硬上限 5 次",10,color="#8FA3C2").pack(anchor="w",padx=14,pady=(0,12))
    a.exit_btn=ctk.CTkButton(bottom,text="退出程序",height=34,fg_color="transparent",hover_color="#233453",
                 text_color="#8FA3C2",font=(FONT,11),command=a.quit)
    a.exit_btn.pack(fill="x")

    # Overview: live hero, four durable metrics, rolling counts, latest outage.
    home=ctk.CTkScrollableFrame(a.views['home'],fg_color="transparent",corner_radius=0,
                                scrollbar_button_color="#D4DDEB")
    home.pack(fill="both",expand=True)
    hero=card(home);hero.pack(fill="x",pady=(0,16))
    hero_top=ctk.CTkFrame(hero,fg_color="transparent");hero_top.pack(fill="x",padx=22,pady=(18,6))
    icon=ctk.CTkFrame(hero_top,width=48,height=48,corner_radius=14,fg_color="#EDF3FF")
    icon.pack(side="left",padx=(0,14));icon.pack_propagate(False)
    ctk.CTkLabel(icon,text="↗",text_color=BLUE,font=("Segoe UI",26,"bold")).pack(expand=True)
    hero_copy=ctk.CTkFrame(hero_top,fg_color="transparent");hero_copy.pack(side="left",fill="x",expand=True)
    label(hero_copy,"连接状态",11,color=MUTED).pack(anchor="w")
    label(hero_copy,textvariable=a.status,size=17,bold=True,wraplength=570,justify="left").pack(anchor="w",pady=(3,0))
    actions=ctk.CTkFrame(hero,fg_color="transparent");actions.pack(fill="x",padx=22,pady=(12,9))
    a.start_btn=button(actions,"开始监控",a.start,True,width=118);a.start_btn.pack(side="left")
    a.stop_btn=button(actions,"停止监控",a.stop_monitor,width=118,state="disabled");a.stop_btn.pack(side="left",padx=10)
    button(actions,"打开认证页",lambda:webbrowser.open(PORTAL),width=120).pack(side="left")
    ctk.CTkButton(actions,text="查看日志 →",fg_color="transparent",text_color=BLUE,hover_color="#F0F4FF",
                 width=110,font=(FONT,12),command=lambda:show('logs')).pack(side="right")
    label(hero,textvariable=a.quota,size=10,color=MUTED).pack(anchor="w",padx=22,pady=(0,2))
    label(hero,textvariable=a.health_text,size=10,color=MUTED).pack(anchor='w',padx=22,pady=(0,15))
    # Actual local telemetry is distinct from the configured authentication target.
    live=card(home);live.pack(fill='x',pady=(0,16))
    livehead=ctk.CTkFrame(live,fg_color='transparent');livehead.pack(fill='x',padx=20,pady=(16,10))
    label(livehead,'正在使用的连接',13,True).pack(side='left')
    ctk.CTkButton(livehead,text='核实运营商',width=92,height=28,fg_color='#EDF3FF',hover_color='#DFE9FF',
        text_color=BLUE,font=(FONT,10),command=a.request_service_check).pack(side='right',padx=(10,0))
    a.online_text=tk.StringVar(value='等待外网检测')
    label(livehead,textvariable=a.online_text,size=10,color=MUTED).pack(side='right')
    row=ctk.CTkFrame(live,fg_color='transparent');row.pack(fill='x',padx=20,pady=(0,12))
    for i in range(3):row.grid_columnconfigure(i,weight=1,uniform='live')
    cells=[]
    for i in range(3):
        cell=ctk.CTkFrame(row,fg_color='#F7F9FD',corner_radius=10)
        cell.grid(row=0,column=i,sticky='nsew',padx=(0,10 if i<2 else 0));cells.append(cell)
    a.wifi_text=tk.StringVar(value='正在读取 WiFi…');a.wifi_detail=tk.StringVar(value='本机无线状态')
    label(cells[0],'WiFi',10,color=MUTED).pack(anchor='w',padx=14,pady=(12,3))
    label(cells[0],textvariable=a.wifi_text,size=16,bold=True,wraplength=205,justify='left').pack(anchor='w',padx=14)
    label(cells[0],textvariable=a.wifi_detail,size=10,color=MUTED,wraplength=205,justify='left').pack(anchor='w',padx=14,pady=(3,12))
    a.target_service_text=tk.StringVar(value='认证目标：'+a.cfg.get('service','中国电信'))
    a.current_service_text=tk.StringVar(value='当前服务：尚未由学校页面核实')
    label(cells[1],'运营商 / 网络服务',10,color=MUTED).pack(anchor='w',padx=14,pady=(12,3))
    label(cells[1],textvariable=a.target_service_text,size=14,bold=True,wraplength=210,justify='left').pack(anchor='w',padx=14)
    label(cells[1],textvariable=a.current_service_text,size=10,color=MUTED,wraplength=205,justify='left').pack(anchor='w',padx=14,pady=(3,12))
    a.down_text=tk.StringVar(value='↓ 采样中');a.up_text=tk.StringVar(value='↑ 采样中');a.speed_detail=tk.StringVar(value='实际网卡流量 · 每 2 秒刷新')
    label(cells[2],'实时下载 / 上传',10,color=MUTED).pack(anchor='w',padx=14,pady=(12,3))
    label(cells[2],textvariable=a.down_text,size=18,bold=True,color=BLUE).pack(anchor='w',padx=14)
    label(cells[2],textvariable=a.up_text,size=13).pack(anchor='w',padx=14)
    a.preferred_text=tk.StringVar(value='正在读取首选 WiFi…')
    label(live,textvariable=a.preferred_text,size=10,color=BLUE,wraplength=650,justify='left').pack(anchor='w',padx=20,pady=(0,3))
    label(live,textvariable=a.speed_detail,size=10,color=MUTED,wraplength=650,justify='left').pack(anchor='w',padx=20,pady=(0,14))
    metrics=ctk.CTkFrame(home,fg_color="transparent");metrics.pack(fill="x",pady=(0,16))
    a.metric_vars={}
    metric_defs=(('disconnected','断连次数','同一段断网只记一次',INK),
                 ('reconnected','重连尝试','包含旧版现存记录',BLUE),
                 ('recovered','成功恢复','以真实外网响应为准','#258654'),
                 ('maximum','最大重连次数','含首次，达到上限停止',INK))
    for i,(key,title,note,color) in enumerate(metric_defs):
        metrics.grid_columnconfigure(i,weight=1,uniform='metric')
        tile=card(metrics);tile.grid(row=0,column=i,sticky="nsew",padx=(0,12 if i<3 else 0))
        label(tile,title,11,color=MUTED).pack(anchor="w",padx=18,pady=(15,2))
        var=tk.StringVar(value="—");a.metric_vars[key]=var
        ctk.CTkLabel(tile,textvariable=var,text_color=color,font=("Segoe UI",34,"bold"),anchor="w").pack(fill="x",padx=18)
        label(tile,note,10,color=MUTED).pack(anchor="w",padx=18,pady=(0,15))
    periods=card(home);periods.pack(fill="x",pady=(0,16))
    label(periods,"最近断连情况",13,True).pack(anchor="w",padx=20,pady=(15,10))
    periodrow=ctk.CTkFrame(periods,fg_color="transparent");periodrow.pack(fill="x",padx=20,pady=(0,16))
    a.recent_vars={}
    for i,(key,title) in enumerate((('day','近 24 小时'),('week','近 7 天'),('month','近 30 天'))):
        periodrow.grid_columnconfigure(i,weight=1,uniform='period')
        box=ctk.CTkFrame(periodrow,fg_color="#F7F9FD",corner_radius=10)
        box.grid(row=0,column=i,sticky="ew",padx=(0,14 if i<2 else 0))
        label(box,title,11,color=MUTED).pack(side="left",padx=16,pady=12)
        var=tk.StringVar(value="—");a.recent_vars[key]=var
        ctk.CTkLabel(box,textvariable=var,font=("Segoe UI",22,"bold"),text_color=INK).pack(side="right",padx=16)
    recent=card(home);recent.pack(fill="x",pady=(0,12))
    recenthead=ctk.CTkFrame(recent,fg_color="transparent");recenthead.pack(fill="x",padx=20,pady=(13,4))
    label(recenthead,"最近一次断连",13,True).pack(side="left")
    ctk.CTkButton(recenthead,text="完整时间轴 →",width=116,fg_color="transparent",text_color=BLUE,
                 hover_color="#F0F4FF",font=(FONT,11),command=lambda:show('axis')).pack(side="right")
    label(recent,textvariable=a.home_last_event,size=12,wraplength=680,justify="left").pack(anchor="w",padx=20,pady=(0,15))
    label(home,textvariable=a.coverage_tip,size=10,color=MUTED,wraplength=720,justify="left").pack(anchor="w",padx=3,pady=(0,8))

    # Outage records, visually quiet table with generous row spacing.
    out=a.views['outages']
    outbar=ctk.CTkFrame(out,fg_color="transparent");outbar.pack(fill="x",pady=(0,14))
    a.timeline_period=tk.StringVar(value="全部记录")
    ctk.CTkOptionMenu(outbar,variable=a.timeline_period,values=("全部记录","近24小时","近7天","近30天"),
        command=lambda _:a.refresh_timeline(),height=38,fg_color="white",button_color="#E8EEF9",
        button_hover_color="#DAE4F6",text_color=INK,dropdown_fg_color="white",dropdown_text_color=INK).pack(side="left")
    button(outbar,"刷新记录",a.refresh_timeline,width=100).pack(side="left",padx=10)
    a.timeline_count=tk.StringVar();label(outbar,textvariable=a.timeline_count,size=11,color=MUTED).pack(side="right")
    table=card(out);table.pack(fill="both",expand=True)
    tablein=tk.Frame(table,bg="white");tablein.pack(fill="both",expand=True,padx=16,pady=16)
    style=ttk.Style(a.root);style.theme_use('clam')
    style.configure('Campus.Treeview',background='white',fieldbackground='white',foreground='#42516C',
                    borderwidth=0,rowheight=48,font=(FONT,10))
    style.configure('Campus.Treeview.Heading',background='#F3F6FC',foreground='#71809B',relief='flat',
                    font=(FONT,10,'bold'),padding=(10,13))
    style.map('Campus.Treeview',background=[('selected','#EAF0FF')],foreground=[('selected','#305CDD')])
    a.timeline_tree=ttk.Treeview(tablein,columns=('start','end','duration','attempts'),show='headings',style='Campus.Treeview')
    for col,title,size in (('start','断连确认时间',205),('end','恢复时间',205),('duration','持续时长',160),('attempts','重连尝试',110)):
        a.timeline_tree.heading(col,text=title);a.timeline_tree.column(col,width=size,minwidth=90,anchor='center')
    a.timeline_tree.tag_configure('alternate',background='#F8FAFE')
    scrollbar=ctk.CTkScrollbar(tablein,command=a.timeline_tree.yview,button_color='#CAD4E4',button_hover_color='#AEBED6')
    a.timeline_tree.configure(yscrollcommand=scrollbar.set);scrollbar.pack(side='right',fill='y');a.timeline_tree.pack(fill='both',expand=True)
    label(out,"持续断网只计一次。监控关闭期间不推断网络状态，旧版缺失时间不补造。",11,color=MUTED).pack(anchor='w',pady=(12,0))

    # Graphical event axis.
    axis=a.views['axis'];axisbar=ctk.CTkFrame(axis,fg_color='transparent');axisbar.pack(fill='x',pady=(0,14))
    a.axis_period=tk.StringVar(value='近7天');a.axis_attempts=tk.BooleanVar(value=False)
    ctk.CTkOptionMenu(axisbar,variable=a.axis_period,values=('全部记录','近24小时','近7天','近30天'),
        command=lambda _:a.refresh_axis(reset=True),height=38,fg_color='white',button_color='#E8EEF9',button_hover_color='#DAE4F6',
        text_color=INK,dropdown_fg_color='white',dropdown_text_color=INK).pack(side='left')
    ctk.CTkSwitch(axisbar,text='显示每次重连尝试',variable=a.axis_attempts,command=a.refresh_axis,
                  font=(FONT,11),progress_color=BLUE,text_color=MUTED).pack(side='left',padx=18)
    button(axisbar,'刷新时间轴',lambda:a.refresh_axis(reset=True),width=110).pack(side='left')
    a.axis_count=tk.StringVar();label(axisbar,textvariable=a.axis_count,size=10,color=MUTED).pack(side='right')
    latestbar=ctk.CTkFrame(axis,fg_color='transparent');latestbar.pack(fill='x',pady=(0,10))
    a.axis_latest=tk.StringVar(value='读取断连记录…')
    a.axis_only_outages=tk.BooleanVar(value=False)
    ctk.CTkSwitch(latestbar,text='只看断连',variable=a.axis_only_outages,command=lambda:a.refresh_axis(reset=True),
                  font=(FONT,11),progress_color=BLUE,text_color=MUTED,width=100).pack(side='left',padx=(0,10))
    ctk.CTkButton(latestbar,textvariable=a.axis_latest,command=a.focus_latest_outage,fg_color='#FFF1F0',
        hover_color='#FFE1DF',text_color='#BD3C39',font=(FONT,11),height=34,anchor='w').pack(side='left',fill='x',expand=True)
    button(latestbar,'错误截图',a.open_diagnostics,width=90).pack(side='right',padx=(10,0))
    axiscard=card(axis);axiscard.pack(fill='both',expand=True)
    axisin=tk.Frame(axiscard,bg='white');axisin.pack(fill='both',expand=True,padx=12,pady=12)
    a.axis_canvas=tk.Canvas(axisin,bg='white',highlightthickness=0)
    axisscroll=ctk.CTkScrollbar(axisin,command=a.axis_canvas.yview,button_color='#CAD4E4')
    a.axis_canvas.configure(yscrollcommand=axisscroll.set);axisscroll.pack(side='right',fill='y');a.axis_canvas.pack(fill='both',expand=True)
    a.axis_canvas.bind('<Configure>',lambda _:a.refresh_axis())
    a.axis_canvas.bind('<MouseWheel>',lambda event:a.axis_canvas.yview_scroll(-int(event.delta/120),'units'))
    label(axis,'红色 断网 / 异常退出   ·   灰色 监控关闭期间   ·   绿色 恢复   ·   蓝色 监控 / 重连',11,color=MUTED).pack(anchor='w',pady=(12,0))

    # Log center.
    logs=a.views['logs'];filters=card(logs);filters.pack(fill='x',pady=(0,14))
    diagbar=ctk.CTkFrame(logs,fg_color='transparent');diagbar.pack(fill='x',pady=(0,10))
    label(diagbar,'按断连事件查看逐步日志、截图与最多3分钟的重连录屏。',11,color=MUTED).pack(side='left')
    button(diagbar,'查看断连资料',a.open_diagnostics,width=120).pack(side='right')
    filterrow=ctk.CTkFrame(filters,fg_color='transparent');filterrow.pack(fill='x',padx=18,pady=16)
    today=datetime.now().strftime('%Y-%m-%d');a.date_start=tk.StringVar(value=today);a.date_end=tk.StringVar(value=today)
    label(filterrow,'日期',11,color=MUTED).pack(side='left',padx=(0,10))
    ctk.CTkEntry(filterrow,textvariable=a.date_start,width=130,height=38,fg_color='#F8FAFD',border_color=LINE,corner_radius=8).pack(side='left')
    label(filterrow,'—',12,color=MUTED).pack(side='left',padx=10)
    ctk.CTkEntry(filterrow,textvariable=a.date_end,width=130,height=38,fg_color='#F8FAFD',border_color=LINE,corner_radius=8).pack(side='left')
    button(filterrow,'查询',a.refresh_logs,True,width=76).pack(side='left',padx=(12,8))
    button(filterrow,'全部日期',a.all_dates,width=90).pack(side='left')
    a.offline_only=tk.BooleanVar(value=False)
    ctk.CTkSwitch(filterrow,text='只看断网日志',variable=a.offline_only,command=a.refresh_logs,
                  progress_color=BLUE,text_color=MUTED,font=(FONT,11)).pack(side='right',padx=(10,0))
    logcard=card(logs);logcard.pack(fill='both',expand=True)
    a.logbox=ctk.CTkTextbox(logcard,fg_color='white',text_color='#42516C',font=(FONT,11),wrap='word',
                          corner_radius=12,scrollbar_button_color='#CAD4E4',state='disabled')
    a.logbox.pack(fill='both',expand=True,padx=12,pady=12)
    a.log_count=tk.StringVar();label(logs,textvariable=a.log_count,size=10,color=MUTED,wraplength=740).pack(anchor='w',pady=(12,0))

    from evidence_view import EvidencePanel
    a.evidence_panel=EvidencePanel(a,a.views['evidence'])

    # Settings.
    settings=ctk.CTkScrollableFrame(a.views['settings'],fg_color='transparent',corner_radius=0)
    settings.pack(fill='both',expand=True)
    form=card(settings);form.pack(fill='x',pady=(0,16))
    label(form,'统一身份认证',15,True).pack(anchor='w',padx=24,pady=(20,4))
    label(form,'密码加密保存在当前 Windows 账户中，验证码在本机识别。',11,color=MUTED).pack(anchor='w',padx=24,pady=(0,18))
    try:
        import json
        identity=json.loads((a.folder/'storage.json').read_text('utf-8'))['id'][:12]
    except (OSError,ValueError,KeyError):identity='隔离测试目录' if a.smoke else '待初始化'
    label(form,f'v{VERSION} · 数据标识 '+identity+'\n'+str(a.folder.resolve()),10,color=MUTED,wraplength=650,justify='left').pack(anchor='w',padx=24,pady=(0,14))
    grid=ctk.CTkFrame(form,fg_color='transparent');grid.pack(fill='x',padx=24,pady=(0,8))
    grid.grid_columnconfigure((0,1),weight=1,uniform='settings')
    a.user=tk.StringVar(value=a.cfg.get('user',''));a.password=tk.StringVar(value=a.cfg.get('password',''))
    a.service=tk.StringVar(value=a.cfg.get('service','中国电信'))
    a.auto=tk.BooleanVar(value=(Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/Startup/YSUAutoNetV3.vbs').exists() if not a.smoke else False)
    for col,(text,var) in enumerate((('学号 / 工号',a.user),('认证密码',a.password))):
        label(grid,text,11,color=MUTED).grid(row=0,column=col,sticky='w',pady=(0,8),padx=(0,18 if col==0 else 0))
        ctk.CTkEntry(grid,textvariable=var,show='●' if col==1 else '',height=42,fg_color='#F8FAFD',
                    border_color=LINE,corner_radius=9).grid(row=1,column=col,sticky='ew',padx=(0,18 if col==0 else 0))
    label(grid,'认证运营商 / 网络服务',11,color=MUTED).grid(row=2,column=0,sticky='w',pady=(20,8))
    ctk.CTkOptionMenu(grid,variable=a.service,values=('中国电信','校园网','中国移动','中国联通'),height=42,
                     fg_color='#F8FAFD',button_color='#E8EEF9',text_color=INK,dropdown_fg_color='white',dropdown_text_color=INK).grid(row=3,column=0,sticky='ew',padx=(0,18))
    label(grid,'用于校园网认证时选择服务；\nWiFi 名称与运营商是两项独立设置。',10,color=MUTED,justify='left').grid(row=3,column=1,sticky='w')
    ctk.CTkSwitch(form,text='开机启动',variable=a.auto,progress_color=BLUE,text_color=INK,font=(FONT,12)).pack(anchor='w',padx=24,pady=(18,20))
    a.auto_correct_service=tk.BooleanVar(value=a.cfg.get('auto_correct_service',True))
    ctk.CTkSwitch(form,text='运营商不一致时自动纠正（计入 5 次限额）',variable=a.auto_correct_service,
        progress_color=BLUE,text_color=INK,font=(FONT,12)).pack(anchor='w',padx=24,pady=(0,16))
    formbar=ctk.CTkFrame(form,fg_color='transparent');formbar.pack(fill='x',padx=24,pady=(0,22))
    button(formbar,'保存设置',a.save,True,width=130).pack(side='left')
    label(formbar,'修改前请先停止监控',11,color=MUTED).pack(side='left',padx=16)
    from wifi_settings import WifiSettings
    a.wifi_panel=WifiSettings(a,settings)
    policy=card(settings);policy.pack(fill='x')
    label(policy,'自动恢复规则',15,True).pack(anchor='w',padx=24,pady=(20,10))
    for text in ('连续多次检测失败后才尝试登录；同一段断网不重复计数。',
                 '认证时可临时关闭 Clash TUN，本轮结束恢复；异常中断后检查恢复标记。',
                 '检测到百度等外网返回真实内容后，自动结束本次断网并恢复待命。',
                 '每次含首次最多尝试 5 次；联网恢复不会清除最近 24 小时配额。'):
        label(policy,'•  '+text,12,color='#62718B',wraplength=820,justify='left').pack(anchor='w',padx=24,pady=5)
    label(policy,' ',4).pack(pady=4)
    from api_docs import ApiPanel
    a.api_panel=ApiPanel(a,a.views['api'])
    show('home')
