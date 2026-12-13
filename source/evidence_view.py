"""Outage-scoped local screenshots, error JSON and MJPEG playback."""
from datetime import datetime
import io
import json
import os
from pathlib import Path
import tkinter as tk
from tkinter import ttk

import customtkinter as ctk
from PIL import Image,ImageTk

from media import incident_files,avi_frames


class EvidencePanel:
    def __init__(self,app,parent):
        from ui import button,label,card,FONT,MUTED,INK
        self.app=app;self.rows={};self.selected=None;self.schedule=None;self.frames=None;self.key=None
        bar=ctk.CTkFrame(parent,fg_color='transparent');bar.pack(fill='x',pady=(0,10))
        self.choice=tk.StringVar(value='暂无断连记录')
        self.menu=ctk.CTkOptionMenu(bar,variable=self.choice,values=['暂无断连记录'],width=350,height=38,
            fg_color='white',button_color='#E8EEF9',text_color=INK,dropdown_fg_color='white',dropdown_text_color=INK,
            command=lambda _:self.refresh(force=True))
        self.menu.pack(side='left')
        button(bar,'刷新',lambda:self.refresh(force=True),width=76).pack(side='left',padx=10)
        button(bar,'打开资料文件夹',self.open_folder,width=130).pack(side='right')
        self.tip=tk.StringVar(value='选择一次断连查看其资料；仅列出实际保存的文件。')
        label(parent,textvariable=self.tip,size=11,color=MUTED).pack(anchor='w',pady=(0,10))
        table=card(parent);table.pack(fill='x',pady=(0,12))
        self.tree=ttk.Treeview(table,columns=('time','type','detail'),show='headings',height=3,style='Campus.Treeview')
        for col,title,width in (('time','保存时间',175),('type','资料类型',100),('detail','说明',470)):
            self.tree.heading(col,text=title);self.tree.column(col,width=width,minwidth=80)
        scroll=ctk.CTkScrollbar(table,command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set);scroll.pack(side='right',fill='y',padx=(0,10),pady=10)
        self.tree.pack(fill='x',padx=12,pady=10)
        self.tree.bind('<<TreeviewSelect>>',self.select)
        actions=ctk.CTkFrame(parent,fg_color='transparent');actions.pack(fill='x',pady=(0,8))
        self.play_btn=button(actions,'播放录屏',self.play,width=100,state='disabled');self.play_btn.pack(side='left')
        self.pause_btn=button(actions,'暂停',self.stop,width=76,state='disabled');self.pause_btn.pack(side='left',padx=8)
        self.open_btn=button(actions,'用系统应用打开',self.open_selected,width=144,state='disabled');self.open_btn.pack(side='left')
        self.file_text=tk.StringVar(value='尚未选择资料')
        label(actions,textvariable=self.file_text,size=10,color=MUTED).pack(side='right')
        preview=card(parent);preview.pack(fill='both',expand=True)
        self.preview=tk.Canvas(preview,bg='white',highlightthickness=0,width=600,height=320)
        self.preview.pack(fill='both',expand=True,padx=12,pady=12)
        self.preview_source=None;self.preview_size=None;self.preview_image=None;self.redraw_schedule=None
        self.preview.bind('<Configure>',lambda _:self.schedule_redraw())
        self.details=ctk.CTkTextbox(preview,fg_color='white',text_color='#42516C',font=('Consolas',11),wrap='word')

    def refresh(self,force=False):
        outages=self.app.ledger.outage_timeline()
        # Online service correction is an incident, not a fabricated outage.
        # Its recording/trace has its own identity and remains viewable here.
        import time
        for path in (self.app.folder/'recordings').glob('*/*/record.json'):
            try:
                row=json.loads(path.read_text('utf-8'))
                if row.get('account')==self.app.ledger.account and row.get('incident_kind') in ('service_correction','api_control'):
                    outages.append(dict(start=row['outage_start'],observed_until=row.get('ended_at') or time.time(),
                        attempts=len(row.get('attempt_ids',[])),attempt_ids=row.get('attempt_ids',[]),kind=row['incident_kind']))
            except (OSError,ValueError,KeyError):pass
        outages.sort(key=lambda r:r['start'],reverse=True)
        choices={datetime.fromtimestamp(r['start']).strftime('%Y-%m-%d %H:%M:%S')+
                 (' · 接口操作' if r.get('kind')=='api_control' else ' · 运营商纠正' if r.get('kind')=='service_correction' else f" · 重连 {r['attempts']} 次"):r for r in outages}
        before=self.choice.get()
        options=list(choices) or ['暂无断连记录']
        self.menu.configure(values=options)
        if before not in choices:self.choice.set(options[0])
        outage=choices.get(self.choice.get())
        files=incident_files(self.app.folder,self.app.ledger,outage) if outage else []
        key=(self.choice.get(),tuple((str(r['path']),r['detail'],r['path'].stat().st_size) for r in files))
        if not force and key==self.key:return
        self.key=key;self.stop();self.selected=None
        self.tree.delete(*self.tree.get_children());self.rows={}
        for n,row in enumerate(files):
            ident=str(n);self.rows[ident]=row
            self.tree.insert('','end',iid=ident,values=(datetime.fromtimestamp(row['time']).strftime('%m-%d %H:%M:%S'),row['type'],row['detail']))
        self.play_btn.configure(state='disabled');self.open_btn.configure(state='disabled')
        self.details.pack_forget();self.preview.pack(fill='both',expand=True,padx=12,pady=12)
        self.preview_source=None;self.preview_size=None
        self.preview_text('本次无截图、错误诊断或录屏。旧版未保存的资料无法补回。' if outage else '现存历史中暂无已确认的断连。')
        self.preview_image=None
        self.tip.set(f'本次有 {len(files)} 项资料；录屏成功、失败均保留，可在下方直接播放。' if files else '本次未保存资料，文件列表为空。')
        self.file_text.set('选择资料查看')
        if files:
            self.tree.selection_set('0');self.select()

    def select(self,event=None):
        selection=self.tree.selection()
        if not selection:return
        if event is not None and self.selected is self.rows[selection[0]]:return
        self.stop();self.selected=self.rows[selection[0]];row=self.selected
        self.open_btn.configure(state='disabled' if row.get('inline') else 'normal')
        self.play_btn.configure(state='normal' if row['type']=='录屏' else 'disabled')
        self.file_text.set(row['path'].name)
        if row.get('inline') or row['path'].suffix in ('.json','.jsonl'):
            self.preview_source=None;self.preview_size=None
            self.preview.pack_forget();self.details.pack(fill='both',expand=True,padx=12,pady=12)
            self.details.configure(state='normal');self.details.delete('1.0','end')
            try:
                from action_trace import trace_text
                if row['type']=='断联诊断':
                    from outage_report import report_text
                    text=report_text(row['path'])
                elif row.get('inline'):text=row['inline']
                elif row['path'].suffix=='.jsonl':text=trace_text(row['path'])
                else:text=json.dumps(json.loads(row['path'].read_text('utf-8')),ensure_ascii=False,indent=2)
                self.details.insert('end',text)
            except (OSError,ValueError):self.details.insert('end','文件暂时不可读，请刷新后重试。')
            self.details.configure(state='disabled')
        else:
            self.details.pack_forget();self.preview.pack(fill='both',expand=True,padx=12,pady=12)
            try:
                if row['type']=='截图':
                    with Image.open(row['path']) as im:self.show_image(im.copy())
                else:
                    frames=avi_frames(row['path'])
                    try:
                        raw=next(frames)
                        with Image.open(io.BytesIO(raw)) as im:self.show_image(im.copy())
                    finally:frames.close()
            except (OSError,ValueError,StopIteration,tk.TclError) as exc:self.preview_failure(exc)

    def preview_text(self,text):
        self.preview.delete('all');self.preview_image=None
        self.preview.create_text(16,24,text=text,anchor='nw',width=max(200,self.preview.winfo_width()-32),fill='#62718B')

    def schedule_redraw(self):
        if self.redraw_schedule:
            try:self.app.root.after_cancel(self.redraw_schedule)
            except tk.TclError:pass
        try:self.redraw_schedule=self.app.root.after_idle(self.redraw_image)
        except tk.TclError:pass

    def preview_failure(self,exc):
        self.preview_source=None;self.preview_size=None
        try:self.stop();self.preview_text('预览暂时不可用，可用系统应用打开原文件。监控继续运行。')
        except tk.TclError:pass
        # A media-rendering failure must not stop the network worker.
        self.app.log('资料预览异常：'+type(exc).__name__+'；已停止本次预览，监控继续运行',kind='preview_error')

    def show_image(self,image):
        self.preview_source=image.copy();self.preview_size=None;self.redraw_image()

    def redraw_image(self):
        self.redraw_schedule=None
        if self.preview_source is None:return
        try:
            if not self.preview.winfo_exists() or not self.preview.winfo_ismapped():return
            size=(max(1,self.preview.winfo_width()-24),max(1,self.preview.winfo_height()-24))
            if size==self.preview_size:return
            image=self.preview_source.copy();image.thumbnail(size)
            photo=ImageTk.PhotoImage(image,master=self.preview)
            self.preview.delete('all')
            self.preview.create_image(self.preview.winfo_width()//2,self.preview.winfo_height()//2,image=photo)
            self.preview_image=photo;self.preview_size=size
        except (tk.TclError,OSError,ValueError) as exc:self.preview_failure(exc)

    def play(self):
        if not self.selected or self.selected['type']!='录屏':return
        self.stop();self.frames=avi_frames(self.selected['path'])
        self.pause_btn.configure(state='normal');self.play_btn.configure(state='disabled');self._next_frame()

    def _next_frame(self):
        if self.frames is None:return
        try:
            raw=next(self.frames)
            with Image.open(io.BytesIO(raw)) as im:self.show_image(im.copy())
            self.schedule=self.app.root.after(500,self._next_frame)
        except (StopIteration,OSError,ValueError):self.stop()

    def stop(self):
        if self.schedule:
            try:self.app.root.after_cancel(self.schedule)
            except tk.TclError:pass
            self.schedule=None
        if self.frames:
            self.frames.close();self.frames=None
        self.pause_btn.configure(state='disabled')
        self.play_btn.configure(state='normal' if self.selected and self.selected['type']=='录屏' else 'disabled')

    def open_selected(self):
        if self.selected and not self.selected.get('inline') and self.selected['path'].exists():os.startfile(str(self.selected['path']))

    def open_folder(self):
        folder=self.selected['path'].parent if self.selected else self.app.folder
        os.startfile(str(folder))
