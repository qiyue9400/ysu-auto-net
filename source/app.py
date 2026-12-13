"""YSU AutoNet v3: one worker, persistent limits, local CAPTCHA OCR."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import logging
import faulthandler
import os
from pathlib import Path
import queue
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import ttk, messagebox
import webbrowser

from safety import (VERSION, Ledger, Denied, Cancelled, InstanceLock, data_dir,
                    load_settings, save_settings)
from network import probe, probe_portal, portal_link_sample, current_ssid, has_wired_link, OFFICIAL_PORTAL, PORTAL, PORTAL_APP, trusted_auth
from portal import Portal, LocalOCR
from lifecycle import RunSession, setup_logging
from diagnostics import Diagnostics
from coordination import automatic_turn,operation_lock
from outage_report import OutageReport

TITLE = f"校园网自动重连 v{VERSION}"
BG = "#F4F7FB"


def startup_path():
    return Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/YSUAutoNetV3.vbs"


def set_startup(enabled):
    path = startup_path()
    if enabled:
        command = f'"{sys.executable}"' if getattr(sys, "frozen", False) else f'"{sys.executable}" "{Path(__file__).resolve()}"'
        command += " --tray"
        path.write_text('Set ws = CreateObject("Wscript.Shell")\nws.Run "' +
                        command.replace('"', '""') + '", 0, False\n', encoding="utf-16")
    else:
        path.unlink(missing_ok=True)


class App:
    def __init__(self, root, folder=None, smoke=False, run=None, logger=None):
        self.root, self.folder = root, Path(folder or data_dir())
        self.folder.mkdir(parents=True, exist_ok=True)
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.worker = None
        self.tray = None
        self.smoke = smoke
        self.closing = False
        self.run_session=run
        self.error_times={}
        self.recording=None
        self.api=None
        self.api_handoff=False
        self.network_operation_lock=threading.Lock()
        self.telemetry=None
        self.network_snapshot={}
        self.service_observation=None
        self.last_wifi_attempt={}
        self.fallback_wifi=None
        self.outage_report=None
        self.recovered_report=None
        self.next_outage_sample=0
        self.service_check_requested=threading.Event()
        self.next_service_check=0
        self.last_service_ssid=None
        self.logger=logger or setup_logging(self.folder)
        if run:run.on_error=self.persistence_failed
        self.cfg = load_settings(self.folder) if not smoke else dict(user="",password="",wifi_list=[],
                            service="中国电信",autostart=False,monitor_enabled=False)
        from network_status import normalize_priorities
        self.cfg['wifi_list']=normalize_priorities(self.cfg.get('wifi_list',[]))
        self.cfg.setdefault('prefer_wifi',True)
        self.cfg.setdefault('auto_correct_service',True)
        self.ledger = Ledger(self.folder / "safety.db", self.cfg.get("user", ""))
        imported=0;legacy_count=0
        reports=run.attach(self.ledger) if run else []
        if run:self.ledger.recover_previous_session(report_unclean=not run.had_unclean and not smoke)
        for report in reports:self.logger.warning(report)
        if not smoke:
            from legacy import import_legacy
            if not run:self.ledger.recover_previous_session()
            imported,legacy_count=import_legacy(self.ledger,[
                (Path(os.environ.get("APPDATA",""))/"YSUAutoNet/logs/auto_net.log","旧版用户数据"),
                (Path.home()/"ysu_auto_net/logs/auto_net.log","旧版程序目录")])
        self.offline = self.ledger.connection_state() == -1
        self.last_stats_refresh = 0
        self.last_history_refresh = 0
        # Write the launch event BEFORE constructing widgets: startup errors
        # must not leave a visible but unrecorded partial window.
        self.log(f"v{VERSION} 已启动；WiFi 优先级、实时连接信息、故障档案与重连录屏已开启，最多 5 次",kind='program_start')
        self.log('当前数据目录：'+str(self.folder.resolve()),kind='storage')
        root.report_callback_exception=self.ui_exception
        root.title(TITLE)
        root.geometry("920x800")
        root.minsize(860, 720)
        root.configure(bg=BG)
        self.build()
        if not self.cfg.get('monitor_enabled',True):self.status.set('监控已停止 · 点击开始监控后自动重连')
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.drain)
        if imported:
            self.log(f"已导入现存旧版日志 {legacy_count} 条；标注旧版来源，缺失历史不补造")
        if not smoke:
            save_settings(self.folder, self.cfg)
            from network_status import Telemetry
            self.telemetry=Telemetry(lambda state:self.events.put(('network_status',state)))
            self.telemetry.start()
            try:
                from api_runtime import ApiController
                self.api=ApiController(self)
                self.api.start()
            except Exception as exc:
                if self.api:self.api.error=type(exc).__name__
                self.log('本机 API 未启动：'+type(exc).__name__+'；原有监控继续运行',kind='api')
            self.make_tray()
            if self.cfg.get("monitor_enabled", True) and self.cfg.get("user") and self.cfg.get("password"):
                root.after(1000, self.start)
            if "--tray" in sys.argv and self.tray:
                root.after(1500, root.withdraw)
        else:
            self.smoke_after = root.after(800, self.quit)

    def build(self):
        from ui import build_ui
        build_ui(self)

    def log(self,text,kind=None,persist=True):
        # Never log request URLs, credentials, CAPTCHA text, or exception payloads.
        try:
            if kind is None:
                kind='paused' if any(s in text for s in ("已暂停","安全暂停","停止自动登录")) else 'info'
            if persist:self.ledger.add_event(text,kind,self.offline)
            self.logger.info(text)
        except Exception:
            self.persistence_failed()
            return False
        self.events.put(("log",datetime.now().strftime("%H:%M:%S")+"  "+text))
        return True

    def persistence_failed(self):
        self.stop.set()
        self.events.put(('status','实时日志无法保存，已停止自动登录，请检查磁盘与权限'))

    def record_exception(self,exc_type,tb,where):
        signature=(where,exc_type.__name__)
        if time.monotonic()-self.error_times.get(signature,-1000)<60:return
        self.error_times[signature]=time.monotonic()
        frames=traceback.extract_tb(tb) if tb else []
        location=' → '.join(f'{Path(f.filename).name}:{f.lineno} {f.name}' for f in frames[-4:])
        message=f'{where}：{exc_type.__name__}；{location}；自动登录已暂停，已保存异常记录'
        self.stop.set()
        if self.run_session:
            try:self.run_session.record_error(exc_type.__name__)
            except Exception:pass
        self.log(message,kind='error')
        try:
            ref=Diagnostics(self.folder,self.cfg).no_page('runtime',message,where)
            self.log('错误诊断已保存：'+ref,kind='diagnostic')
        except Exception:pass
        self.set_status('运行异常已记录，自动登录已停止；可在日志中心查看')

    def ui_exception(self,exc_type,value,tb):
        self.record_exception(exc_type,tb,'界面回调异常')

    def set_status(self,text):
        self.events.put(("status",text))

    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def start(self):
        if self.busy():
            return
        if not self.cfg.get("user") or not self.cfg.get("password"):
            messagebox.showinfo(TITLE,"请在账号与设置中填写并保存账号密码。")
            return
        self.stop=threading.Event()
        self.cfg["monitor_enabled"]=True
        self.outage_report=None
        self.recovered_report=None
        save_settings(self.folder,self.cfg)
        self.start_btn.configure(state="disabled");self.stop_btn.configure(state="normal")
        self.worker=threading.Thread(target=self.worker_main,daemon=True)
        self.worker.start()

    def stop_monitor(self):
        if getattr(self,'api',None):self.api.request_cancel(resume=False)
        self.stop.set()
        if self.recording:self.recording.request_finish('用户停止监控，录屏保留')
        self.cfg["monitor_enabled"]=False
        save_settings(self.folder,self.cfg)
        self.set_status("正在停止；后续登录提交已禁止")
        self.log("已请求停止；停止状态会跨重启保存")
        self.stop_btn.configure(state="disabled")

    def worker_main(self):
        try:
            self.ledger.mark_monitor(True)
            asyncio.run(self.monitor())
        except Exception as exc:
            try:self.ledger.pause("监控或持久化保护发生异常，请检查日志并人工处理")
            except Exception:pass
            self.log("监控已安全暂停："+type(exc).__name__)
            self.set_status("保护性暂停：运行异常，请人工处理")
            self.record_exception(type(exc),exc.__traceback__,'监控线程异常')
        finally:
            if getattr(self,'recording',None) and self.recording.active:
                try:asyncio.run(self.recording.finish('监控结束或用户停止，录屏保留'))
                except Exception:pass
            try:self.ledger.mark_monitor(False)
            except Exception:pass
            self.events.put(("log",""))
            self.events.put(("done",))

    async def wait(self,seconds):
        end=time.monotonic()+seconds
        while not self.stop.is_set() and time.monotonic()<end:
            await asyncio.sleep(min(.25,max(0,end-time.monotonic())))

    async def attempt(self,ocr,attempt_id=None,trace=None,cfg_override=None):
        config=dict(self.cfg);config.update(cfg_override or {})
        task=asyncio.create_task(Portal(self.folder,config,self.stop,self.log,ocr,attempt_id,getattr(self,'recording',None),trace).run())
        try:
            while not task.done():
                if self.stop.is_set():
                    task.cancel()
                    try:await task
                    except (asyncio.CancelledError,Cancelled):pass
                    raise Cancelled()
                await asyncio.wait([task],timeout=.2)
            return task.result()
        finally:
            if not task.done():
                task.cancel()

    async def monitor(self):
        try:
            await self.monitor_loop()
        finally:
            await self.end_recording('监控结束或用户停止，录屏保留')

    async def end_recording(self,reason):
        recording=getattr(self,'recording',None)
        if recording and recording.active:await recording.finish(reason)

    async def begin_recording(self,attempt_id):
        from media import Recording
        outages=self.ledger.outage_timeline()
        if not outages:return
        start=outages[0]['start']
        current=getattr(self,'recording',None)
        if current and current.record['outage_start']==start:
            if current.active:current.add_attempt(attempt_id)
            return
        if Recording.already_recorded(self.folder,self.ledger.account,start):return
        try:
            self.recording=Recording(self.folder,self.ledger.account,start,dict(self.cfg),self.log,
                on_end=lambda:self.events.put(('hide',)))
            self.recording.add_attempt(attempt_id);self.recording.start()
            self.log('本次断连开始录屏；联网、停止尝试或3分钟上限，先到即结束',kind='recording')
        except Exception as exc:
            self.recording=None
            self.log('录屏启动失败：'+type(exc).__name__+'；登录安全限制继续生效',kind='error')

    def observe_outage(self,state,changed):
        now=time.monotonic()
        report=getattr(self,'outage_report',None)
        if report is None:
            recent=self.ledger.outage_timeline()
            if not recent or recent[0]['end'] is not None:return
            report=OutageReport(self.folder,self.ledger.account,recent[0]['start'],self.logger)
            self.outage_report=report
            phase='确认断联' if changed else '监控续接时仍断联'
        elif now>=self.next_outage_sample:
            phase='持续断联复查'
        else:return
        self.next_outage_sample=now+180
        report.snapshot(phase,external_checks=list(state.checks))

    def finish_outage_report(self,state):
        report=getattr(self,'outage_report',None)
        if report is None:
            recent=self.ledger.outage_timeline()
            if recent:
                saved=OutageReport(self.folder,self.ledger.account,recent[0]['start'],self.logger)
                if saved.path.is_file():report=saved
        if report is not None:
            report.snapshot('外网恢复',external_checks=list(state.checks))
            self.recovered_report=report
        self.outage_report=None

    async def portal_preflight(self,lease,ssid,*,tun=False):
        from network import connection_error
        from proxy_guard import owned_call
        from service_guard import read_current_service

        report=getattr(self,'outage_report',None)
        compare=report is not None and tun and ssid not in report.compared_networks

        def diag_step(scope):
            return lambda phase, **fields: report.record('认证入口 '+phase,scope=scope,ssid=ssid,**fields)

        async def compare_path(scope):
            try:
                await asyncio.to_thread(portal_link_sample,self.stop,diag_step(scope))
            except Exception as exc:
                report.record('Clash 路径采样未完成',scope=scope,error=connection_error(exc))

        self.set_status('正在只读核实学校认证入口')
        try:
            if compare:
                report.compared_networks.add(ssid)
                await compare_path('切换前 · 仅 TCP/TLS')
            if self.stop.is_set():return 'skipped'
            suspended=await owned_call(lease.acquire)
            if self.stop.is_set():return 'skipped'
            if compare and suspended and await asyncio.to_thread(current_ssid)==ssid:
                await compare_path('临时关闭 TUN 后 · 仅 TCP/TLS')
            if report:
                report.record('认证入口复查开始',ssid=ssid,tun_suspended=bool(suspended))
                entry=await asyncio.to_thread(probe_portal,self.stop,diag_step('入口只读 GET'))
                report.record('认证入口复查结束',ssid=ssid,reachable=entry.reachable,rate_limited=entry.rate_limited,
                              unknown_redirect=entry.unknown_redirect,official_entry=entry.official_entry,
                              portal_entry=entry.portal_entry,portal_app=entry.portal_app)
            else:
                entry=await asyncio.to_thread(probe_portal,self.stop)
            for step in entry.checks:
                self.log(f'认证入口复查 [{ssid or "无 WiFi"}] {step}',kind='action')
            if self.stop.is_set() or await asyncio.to_thread(current_ssid)!=ssid:return 'skipped'
            if entry.rate_limited:
                self.ledger.pause('学校认证入口返回限频或锁定，已停止自动登录')
                self.log('学校认证入口返回 HTTP 429 或 423，已停止自动登录',kind='paused')
                return 'skipped'
            if not entry.reachable:return 'entry_redirect' if entry.unknown_redirect else 'unavailable'
            entry_state={}
            try:
                entry_options={}
                if entry.resolved_url and trusted_auth(entry.resolved_url):
                    entry_options=dict(entry_url=entry.resolved_url,entry_state=entry_state,target=self.cfg.get('service','中国电信'))
                elif entry.official_entry:
                    entry_options=dict(entry_url=OFFICIAL_PORTAL,entry_state=entry_state,target=self.cfg.get('service','中国电信'))
                elif entry.portal_app:
                    entry_options=dict(entry_url=PORTAL_APP,entry_state=entry_state,target=self.cfg.get('service','中国电信'))
                proof=await read_current_service(self.folder,self.stop,self.cfg.get('user',''),fresh=True,**entry_options)
            except Cancelled:
                return 'skipped'
            except Exception as exc:
                self.log('认证前只读状态未能核实：'+connection_error(exc),kind='service_check')
                proof=None
            if self.stop.is_set() or await asyncio.to_thread(current_ssid)!=ssid:return 'skipped'
            if entry_state.get('limited'):
                self.ledger.pause('学校门户提示登录受限或凭据错误，已暂停自动登录')
                self.log('独立门户预检发现认证限制，已暂停',kind='paused')
                return 'skipped'
            if proof:
                account='本机配置账号' if proof['account_matches'] else '其他账号或账号未核实'
                self.log(f'学校已有在线会话：{account} · {proof["service"]}；外网仍需核实',kind='service_check')
                self.events.put(('service_observation',dict(service=proof['service'],ssid=ssid,at=time.time())))
                if report:report.record('校园网会话已有在线记录',service=proof['service'],account_matches=proof['account_matches'])
                if (await asyncio.to_thread(probe)).online:return 'skipped'
                return 'unavailable'
            if entry_state.get('missing_page'):
                reason=entry_state.get('reason','页面不存在(404)')
                self.log('学校认证页只读核实：'+reason,kind='action')
                if report:report.record('学校门户页面识别',page=reason,ssid=ssid)
                return 'unavailable'
            if entry.portal_app:
                page_kind=entry_state.get('page','未识别到可操作页面')
                self.log('学校 /portal/ 入口只读核实：'+page_kind,kind='action')
                if report:report.record('学校门户页面识别',page=page_kind,ssid=ssid)
                return 'portal_app_ready' if entry_state.get('page') else 'unavailable'
            if entry_state.get('page') and report:
                report.record('学校门户页面识别',page=entry_state['page'],ssid=ssid)
            if entry.official_entry:return 'official_ready'
            if entry.portal_entry:return 'portal_ready'
            return 'ready'
        except Exception as exc:
            self.log('认证入口复查未完成：'+connection_error(exc),kind='action')
            return 'skipped'
        finally:
            restored=await owned_call(lease.restore)
            if report:report.record('Clash 状态复原',confirmed=bool(restored))

    async def defer_portal(self,ssid,entry_failures,*,unrecognized=False):
        count=entry_failures.get(ssid,(0,0))[0]+1
        delay=60 if count==1 else 180
        entry_failures[ssid]=(count,time.monotonic()+delay)
        reason='认证入口跳转未识别' if unrecognized else '认证路径暂不可用'
        self.set_status(reason+' · 等待复查')
        self.log(f'{ssid or "当前网络"} {reason}，{delay} 秒后可再次检查',kind='action')
        return count>=2 and await self.prefer_network(failed_ssid=ssid)

    async def monitor_loop(self):
        failures=0;last_check_log=0;last_online=None
        entry_failures={}
        last_proxy=None
        from proxy_guard import TunLease,inspect as inspect_proxy
        from action_trace import ActionTrace
        def recovery_action(label,result,**kw):
            self.log(label+'：'+result+'；'+kw.get('detail',''),kind='action')
        recovery=TunLease(self.folder,recovery_action)
        ocr=LocalOCR()
        self.log("监控已开始；连续 3 次外网检测失败后才核实认证")
        while not self.stop.is_set():
            with automatic_turn(self) as granted:
                if granted:
                    if recovery.path.exists():
                        if not await asyncio.to_thread(recovery.restore):
                            self.set_status('正在等待恢复上次 TUN 状态；暂不认证')
                            await self.wait(30);continue
                    if (self.folder/'api-tun-restore.json').exists():
                        from api_runtime import recover_api_tun
                        if not await asyncio.to_thread(recover_api_tun,self.folder,self.logger):
                            self.set_status('正在恢复上次 API 接管的 TUN 状态，暂不认证');await self.wait(30);continue
                    if await self.prefer_network(restore_only=failures>0 or self.offline):failures=0
            if self.stop.is_set():break
            state=await asyncio.to_thread(probe)
            self.events.put(('probe_state',state.online))
            self.ledger.heartbeat()
            if self.stop.is_set():break
            if state.online!=last_online or time.monotonic()-last_check_log>=60:
                self.log('外网检测：'+('在线，监控持续运行' if state.online else '外网暂不可达，继续核实'),kind='network_check')
                last_online=state.online;last_check_log=time.monotonic()
            if not state.online:
                for item in getattr(state,'checks',()):
                    self.log('外网探测步骤：'+item,kind='action')
            if self.stop.is_set():break
            s=self.ledger.status()
            if state.online:
                entry_failures.clear()
                await self.end_recording('检测到外网恢复')
                changed,old=self.ledger.confirm_connection(True)
                self.offline=False
                if changed and old==-1:
                    self.events.put(("log",""))
                    self.logger.info("网络已恢复（自动、手动或系统恢复）")
                    self.finish_outage_report(state)
                failures=0
                if getattr(self,'api_handoff',False):
                    self.set_status('网络连接正常 · 接口操作进行中，监测持续运行')
                    await self.wait(5);continue
                if s["paused"] or s["episode"]:
                    self.ledger.stable_online()
                    self.log("外网站点已返回正常内容，自动恢复待命；24 小时配额与冷却记录保留")
                with automatic_turn(self) as granted:
                    if granted and await self.check_service(ocr):
                        await self.wait(5);continue
                self.set_status("网络连接正常 · 正在持续监控")
                await self.wait(30);continue
            failures+=1
            if failures>=3:
                changed,_=self.ledger.confirm_connection(False)
                self.offline=True
                if changed:
                    self.events.put(("log",""))
                    self.logger.info("连续 3 次检测失败，确认一次断网")
                self.observe_outage(state,changed)
            if getattr(self,'api_handoff',False):
                self.set_status('外网暂不可达 · 接口正在处理，软件持续监测并记录断连')
                await self.wait(5);continue
            if s["paused"]:
                await self.end_recording('软件已暂停自动尝试')
                self.set_status("自动登录已暂停："+s["paused"])
                await self.wait(30);continue
            if s["used"]>=5 or s["episode"]>=5:
                self.ledger.pause("已达到最多 5 次尝试上限，请人工处理")
                self.log("5 次上限已生效；不会再提交登录")
                await self.end_recording('达到最多5次尝试上限')
                continue
            if failures<3:
                self.set_status(f"外网检测异常 {failures}/3；暂不登录")
                await self.wait(20);continue
            if s["now"]<s["next_at"]:
                self.set_status(f"重试冷却中，还需 {int(s['next_at']-s['now'])+1} 秒")
                await self.wait(5);continue
            with automatic_turn(self) as granted:
                if not granted:
                    await self.wait(1);continue
                ssid=await asyncio.to_thread(current_ssid)
                if not ssid and not await asyncio.to_thread(has_wired_link):
                    self.set_status('等待无线网卡或 WiFi 连接恢复 · 暂停认证')
                    self.log('未检测到 WiFi 或有线连接；等待网卡和已保存网络恢复',kind='wifi')
                    await self.wait(30);continue
                self.log('重连前检查连接：'+('WiFi '+ssid if ssid else '有线网络'),kind='action')
                proxy=await asyncio.to_thread(inspect_proxy)
                if proxy['detail']!=last_proxy:
                    self.log('重连前检查代理：'+proxy['detail'],kind='action');last_proxy=proxy['detail']
                if proxy['tun'] and not proxy.get('controllable'):
                    self.set_status(proxy['detail']);await self.wait(30);continue
                now=time.monotonic()
                check_after=entry_failures.get(ssid,(0,0))[1]
                if check_after>now:
                    await self.wait(min(30,check_after-now));continue
                preflight=await self.portal_preflight(recovery,ssid,tun=proxy['tun'])
                if self.stop.is_set():break
                if recovery.path.exists():
                    self.set_status('等待恢复 Clash TUN 状态');await self.wait(30);continue
                if preflight in ('unavailable','entry_redirect'):
                    if await self.defer_portal(ssid,entry_failures,unrecognized=preflight=='entry_redirect'):
                        failures=0
                        entry_failures.clear()
                    await self.wait(5);continue
                if preflight not in ('ready','official_ready','portal_ready','portal_app_ready'):
                    await self.wait(30);continue
                try:
                    attempt_id=self.ledger.reserve(self.stop)
                except Denied as exc:
                    await self.end_recording('登录安全保护拒绝继续尝试')
                    self.set_status(str(exc));await self.wait(10);continue
                self.log(f"开始自动尝试 #{attempt_id}；最近 24 小时累计 {self.ledger.status()['used']}/5",persist=False)
                if self.stop.is_set():
                    self.ledger.finish(attempt_id,'cancelled',detail='日志保存失败，已取消后续登录')
                    break
                self.set_status("正在核实认证页面并尝试登录")
                await self.begin_recording(attempt_id)
                try:
                    outage=self.ledger.outage_timeline()[0]['start']
                    trace=ActionTrace(self.folder,self.ledger.account,outage,attempt_id,self.log,
                                      report=getattr(self,'outage_report',None))
                    trace.event('检测断网并检查重连配额','完成',detail=f"连续三次外网失败；本次 {self.ledger.status()['episode']}/5，24 小时 {self.ledger.status()['used']}/5")
                    trace.event('检查 WiFi 与代理','完成',detail=('WiFi 已连接' if ssid else '已检查网络连接')+'；'+proxy['detail'])
                    if preflight=='portal_app_ready':
                        trace.event('打开已核实的学校门户','完成',url=PORTAL_APP)
                        result=await self.attempt(ocr,attempt_id,trace,{'use_official_entry':True,'use_portal_app':True})
                    elif preflight=='portal_ready':
                        trace.event('通过学校固定认证入口进入认证','完成',url=PORTAL)
                        result=await self.attempt(ocr,attempt_id,trace,{'use_portal_entry':True})
                    elif preflight=='official_ready':
                        trace.event('选择学校官方 HTTPS 入口','完成',url=OFFICIAL_PORTAL)
                        result=await self.attempt(ocr,attempt_id,trace,{'use_official_entry':True})
                    else:
                        result=await self.attempt(ocr,attempt_id,trace)
                    if getattr(result,'service',''):
                        self.events.put(('service_observation',dict(service=result.service,ssid=ssid,at=time.time())))
                    detail=result.detail+('；诊断：'+result.diagnostic if result.diagnostic else '')
                    self.ledger.finish(attempt_id,result.kind,result.detail if result.pause else "",detail=detail)
                    final=self.ledger.status()
                    if final['paused']:
                        trace.event('停止自动认证','已暂停',detail=final['paused'])
                        await self.end_recording('软件已停止尝试：'+final['paused'])
                    elif result.kind!='success':
                        trace.event('进入重试冷却','等待',detail='下一次最早 '+datetime.fromtimestamp(final['next_at']).strftime('%Y-%m-%d %H:%M:%S')+'；次数和冷却跨重启保留')
                        if result.kind in ('entry_network','entry_redirect') and await self.defer_portal(
                                ssid,entry_failures,unrecognized=result.kind=='entry_redirect'):
                            failures=0
                            entry_failures.clear()
                    self.log(result.detail,persist=False)
                    self.set_status(result.detail)
                    if result.pause or result.kind=='success':
                        # Completion must leave no auth window or desktop toast.
                        self.events.put(('hide',))
                except Cancelled:
                    self.ledger.finish(attempt_id,"cancelled",detail='用户停止监控，已取消本次流程')
                    self.log('本次自动重连已取消',persist=False)
                    break
                except Exception as exc:
                    ref=''
                    try:
                        ref=Diagnostics(self.folder,self.cfg,attempt_id).no_page('exception','认证流程未正常返回','监控调用认证',exc)
                        self.log('错误诊断已保存：'+ref,kind='diagnostic')
                    except Exception:pass
                    self.ledger.finish(attempt_id,"exception","浏览器或登录流程异常，已暂停，请人工检查",detail='异常类型：'+type(exc).__name__+('；诊断：'+ref if ref else ''))
                    self.log("登录流程安全暂停："+type(exc).__name__)
                    await self.end_recording('登录异常，软件停止自动尝试')
            await self.wait(5)
        self.set_status("监控已停止；不会自动提交登录")
        self.log("监控线程已结束")

    def request_service_check(self):
        self.service_check_requested.set()
        self.set_status('已请求只读核实学校运营商；监控运行时 30 秒内更新')

    async def check_service(self,ocr):
        if not getattr(self,'telemetry',None):return False
        from service_guard import read_current_service,CorrectionGuard
        ssid=await asyncio.to_thread(current_ssid)
        report=getattr(self,'recovered_report',None)
        if ssid not in {w['ssid'] for w in self.cfg.get('wifi_list',[])}:
            if report:
                report.record('恢复后运营商核实',result='当前无线网络未配置核实')
                self.recovered_report=None
            return False
        now=time.monotonic()
        if not report and ssid==self.last_service_ssid and now<self.next_service_check and not self.service_check_requested.is_set():return False
        self.recovered_report=None
        self.service_check_requested.clear();self.last_service_ssid=ssid;self.next_service_check=now+300
        try:
            proof=await read_current_service(self.folder,self.stop,self.cfg.get('user',''))
            if self.stop.is_set() or await asyncio.to_thread(current_ssid)!=ssid:
                if report:report.record('恢复后运营商核实',result='已停止或连接变化')
                return False
            if report:report.record('恢复后运营商核实',result='学校已确认' if proof else '未核实',
                                    ssid=ssid,service=proof['service'] if proof else None)
            if not proof:
                self.log('学校运营商只读核实：当前会话未返回可确认的信息；不提交登录、不猜测服务',kind='service_check');return False
            self.events.put(('service_observation',dict(service=proof['service'],ssid=ssid,at=time.time())))
            target=self.cfg.get('service','中国电信')
            guard=CorrectionGuard(self.folder,self.ledger.account,ssid,target)
            self.log('学校运营商只读核实：'+proof['service']+'；目标：'+target,kind='service_check')
            if proof['service']==target:
                guard.clear();return False
            if not self.cfg.get('auto_correct_service',True) or not proof['account_matches']:
                self.log('运营商与设置不一致；自动纠正已关闭或当前会话账户无法确认，不提交服务切换',kind='service_check');return False
            if guard.pending():
                self.set_status('运营商仍与目标不一致；本网络已纠正过一次，等待人工检查')
                return True
            began=time.time()
            try:ident=self.ledger.reserve(self.stop)
            except Denied as exc:
                self.set_status('运营商纠正受登录保护限制：'+str(exc));return True
            from action_trace import ActionTrace
            from media import Recording
            try:
                guard.mark(ident)
                self.log('运营商纠正开始：'+proof['service']+' → '+target+'；计入 5 次保护额度',kind='service_correction')
                trace=ActionTrace(self.folder,self.ledger.account,began,ident,self.log)
                trace.event('核实服务并预留一次纠正额度','完成',detail=proof['service']+' → '+target)
                self.recording=Recording(self.folder,self.ledger.account,began,dict(self.cfg),self.log,on_end=lambda:self.events.put(('hide',)))
                self.recording.record['incident_kind']='service_correction'
                self.recording.add_attempt(ident);self.recording.start()
                result=await self.attempt(ocr,ident,trace,dict(correct_service=True))
                detail=result.detail+('；诊断：'+result.diagnostic if result.diagnostic else '')
                self.ledger.finish(ident,result.kind,result.detail if result.pause else '',detail=detail)
                if result.service:
                    self.events.put(('service_observation',dict(service=result.service,ssid=ssid,at=time.time())))
                if result.kind=='success' and result.service==target:
                    guard.clear();trace.event('纠正后核实运营商与外网','完成',detail=target)
                else:trace.event('纠正结果未确认','停止',detail='标记跨重启保留，不循环切换服务')
                self.set_status(result.detail)
            except (Cancelled,asyncio.CancelledError):
                self.ledger.finish(ident,'cancelled',detail='运营商纠正已取消；未清除次数和保护标记');raise
            except Exception as exc:
                self.ledger.finish(ident,'exception','服务纠正异常，已停止重复切换',detail=type(exc).__name__)
                Diagnostics(self.folder,self.cfg,ident).no_page('service_correction','服务纠正异常','更多 → 选择服务',exc)
                self.log('服务纠正异常：'+type(exc).__name__+'；保留保护标记',kind='error')
            finally:await self.end_recording('本次运营商纠正结束，资料保留')
            return True
        except (Cancelled,asyncio.CancelledError):raise
        except Exception as exc:
            if report:report.record('恢复后运营商核实',result='读取失败',error=type(exc).__name__)
            self.log('运营商只读核实暂不可用：'+type(exc).__name__+'；不影响断网监控、不提交认证',kind='service_check');return False

    async def prefer_network(self,*,failed_ssid=None,restore_only=False):
        """One deliberate Windows-profile handoff, independent of login quota."""
        if not getattr(self,'telemetry',None):return
        from network_status import wlan_snapshot,choose_wifi,connect_profile
        snapshot=await asyncio.to_thread(wlan_snapshot,True)
        current=snapshot.get('ssid','')
        if snapshot.get('error'):return
        if self.fallback_wifi and (current!=self.fallback_wifi or
                current not in {item['ssid'] for item in self.cfg.get('wifi_list',[])}):
            self.fallback_wifi=None
        if failed_ssid is None and current and (restore_only or self.fallback_wifi):return
        if failed_ssid is not None and (not failed_ssid or current!=failed_ssid):return
        now=time.monotonic()
        blocked={key for key,at in self.last_wifi_attempt.items() if now-at<300}
        target=choose_wifi(self.cfg,snapshot,blocked,fallback=failed_ssid is not None)
        if not target or self.stop.is_set():return
        key=(target['interface'],target['profile'])
        if now-self.last_wifi_attempt.get(key,-1000)<300:return
        reason='认证路径连续不可用，切换备用 WiFi' if failed_ssid is not None else '按优先级请求 WiFi 切换'
        message=reason+'：'+(current or '未连接')+' → '+target['ssid']+'；使用 Windows 已保存配置'
        if failed_ssid is not None and not self.ledger.reserve_wifi_handoff(message):return
        self.last_wifi_attempt[key]=now
        self.set_status('按优先级连接 WiFi：'+target['ssid'])
        if not self.log(message,kind='wifi',persist=failed_ssid is None):return
        report=getattr(self,'outage_report',None)
        if report:report.snapshot('切换 WiFi 前',snapshot,target=target['ssid'])
        try:
            if self.stop.is_set():return
            await asyncio.to_thread(connect_profile,target)
            for _ in range(18):
                if self.stop.is_set():return
                await self.wait(1)
                current=await asyncio.to_thread(wlan_snapshot)
                if (current['ssid']==target['ssid'] and current['profile']==target['profile'] and
                        current['interface']==target['interface']):
                    self.log('WiFi 切换已核实：'+target['ssid']+'；随后检查真实外网与认证状态',kind='wifi')
                    if report:report.snapshot('切换 WiFi 后',current,target=target['ssid'],confirmed=True)
                    if failed_ssid is not None:
                        self.fallback_wifi=target['ssid']
                    self.telemetry.request_refresh()
                    await self.wait(3);return True
            self.log('WiFi 切换未确认成功：'+target['ssid']+'；至少等待 5 分钟再尝试，不重复提交认证',kind='wifi')
            if report:report.snapshot('切换 WiFi 后',current,target=target['ssid'],confirmed=False)
        except Exception as exc:
            self.log('WiFi 切换失败：'+target['ssid']+'；'+type(exc).__name__+'；至少等待 5 分钟',kind='wifi')
            if report:report.record('WiFi 切换失败',target=target['ssid'],error=type(exc).__name__)

    def update_network_status(self,state):
        from network_status import format_rate
        previous=self.network_snapshot
        self.network_snapshot=state
        ssid=state.get('ssid','')
        if previous.get('ssid')!=ssid:self.service_observation=None
        self.wifi_text.set(ssid or ('有线网络' if state.get('adapter') else '未连接 WiFi'))
        signal=state.get('signal');channel=state.get('channel')
        band=('5 GHz' if channel and 32<=channel<=177 else '2.4 GHz' if channel and channel<=14 else '')
        self.wifi_detail.set(state.get('error') or (' · '.join(s for s in (band,f'信号 {signal}%' if signal is not None else '',state.get('adapter','')) if s) or '等待无线连接'))
        self.target_service_text.set('认证目标：'+self.cfg.get('service','中国电信'))
        observed=self.service_observation
        if observed and (observed['ssid']!=ssid or time.time()-observed['at']>1800):observed=None
        suffix='（与目标不一致）' if observed and observed['service']!=self.cfg.get('service','中国电信') else ''
        self.current_service_text.set(('学校已确认：'+observed['service']+suffix) if observed else '当前服务：尚未由学校页面核实')
        self.down_text.set('↓ '+format_rate(state.get('down')))
        self.up_text.set('↑ '+format_rate(state.get('up')))
        link=state.get('rx_link',0)/1_000_000
        self.speed_detail.set(f'无线链路 {link:g} Mbps · 每 2 秒刷新' if link else '实际网卡流量 · 每 2 秒刷新')
        priorities=self.cfg.get('wifi_list',[])
        if priorities:
            first=priorities[0]['ssid']
            available=any(n.get('saved') and n.get('available') and n['ssid']==first for n in state.get('networks',[]))
            suffix='已连接' if ssid==first else '可连接' if available else '当前未发现'
            self.preferred_text.set('首选：'+first+' · '+suffix)
        else:self.preferred_text.set('未设置首选 WiFi')
        self.wifi_panel.update(state)

    def save(self):
        if self.busy():
            messagebox.showinfo(TITLE,"请先停止监控，等待流程结束后再保存。")
            return
        cfg=dict(self.cfg,user=self.user.get().strip(),password=self.password.get(),service=self.service.get(),
                 wifi_list=self.wifi_panel.get(),prefer_wifi=self.prefer_wifi.get(),auto_correct_service=self.auto_correct_service.get(),
                 autostart=self.auto.get())
        try:
            set_startup(cfg["autostart"])
            save_settings(self.folder,cfg)
            self.cfg=cfg
            self.ledger=Ledger(self.folder/"safety.db",cfg["user"])
            if self.run_session:self.run_session.attach(self.ledger)
            self.offline=self.ledger.connection_state()==-1
            self.log("设置已加密保存；登录上限未改变")
            self.update_network_status(self.network_snapshot)
        except Exception as exc:
            messagebox.showerror(TITLE,"保存失败："+type(exc).__name__)


    def make_tray(self):
        try:
            import pystray
            from PIL import Image,ImageDraw
            icon=Image.new("RGBA",(64,64),"#2563EB")
            draw=ImageDraw.Draw(icon);draw.ellipse((13,13,51,51),outline="white",width=5)
            draw.line((25,33,31,40,43,25),fill="white",width=4)
            menu=pystray.Menu(pystray.MenuItem("打开",lambda *_:self.events.put(("show",)),default=True),
                              pystray.MenuItem("停止监控",lambda *_:self.events.put(("stop",))),
                              pystray.MenuItem("退出",lambda *_:self.events.put(("quit",))))
            self.tray=pystray.Icon("YSUAutoNetV3",icon,TITLE,menu)
            self.tray.run_detached()
        except Exception:
            self.tray=None
            self.log("托盘不可用，关闭窗口将退出程序")

    def on_close(self):
        if self.tray:
            self.root.withdraw()
        else:self.quit()

    def quit(self):
        if hasattr(self,'evidence_panel'):self.evidence_panel.stop()
        if self.recording:self.recording.request_finish('程序退出，录屏保留')
        self.closing=True
        if getattr(self,'api',None):self.api.request_shutdown()
        self.stop.set()
        if self.telemetry:self.telemetry.stop.set()
        self.start_btn.configure(state="disabled");self.stop_btn.configure(state="disabled")
        self.set_status("正在退出，后续登录已禁止")
        self.wait_exit()

    def wait_exit(self):
        if self.busy() or (getattr(self,'api',None) and not self.api.closed.is_set()):
            self.root.after(150,self.wait_exit);return
        if self.tray:self.tray.stop()
        self.root.destroy()

    def drain(self):
        if self.closing:return
        try:self._drain()
        except Exception as exc:self.record_exception(type(exc),exc.__traceback__,'界面刷新异常')
        finally:
            if not self.closing:self.root.after(250,self.drain)

    def _drain(self):
        logs_dirty=False
        try:
            while True:
                item=self.events.get_nowait()
                if item[0]=="log":
                    logs_dirty=True
                elif item[0]=="status":self.status.set(item[1])
                elif item[0]=="done":
                    if not self.closing:
                        # A queue message can arrive just before the thread returns.
                        self.root.after(150,self.refresh_buttons)
                elif item[0]=="show":self.root.deiconify();self.root.lift()
                elif item[0]=='hide':self.root.withdraw() if self.tray else self.root.iconify()
                elif item[0]=="stop":self.stop_monitor()
                elif item[0]=="quit":self.quit();return
                elif item[0]=="notify" and self.tray:self.tray.notify(item[1],TITLE)
                elif item[0]=='network_status':self.update_network_status(item[1])
                elif item[0]=='api_call':self.api_main_call(item[1])
                elif item[0]=='service_observation':
                    self.service_observation=item[1];self.update_network_status(self.network_snapshot)
                elif item[0]=='probe_state':
                    self.online_text.set('外网可用' if item[1] else '外网检测未通过，正在核实')
                    if not item[1]:
                        self.service_observation=None;self.update_network_status(self.network_snapshot)
        except queue.Empty:pass
        try:
            s=self.ledger.status()
            self.quota.set(f"本次断网尝试 {s['episode']}/5  ·  最近 24 小时配额已用 {s['used']}/5  ·  验证码本地识别")
            if time.monotonic()-self.last_stats_refresh>=1:
                totals=self.ledger.statistics()
                self.stats.set(f"断连次数 {totals['disconnected']}  ·  重连次数（尝试）{totals['reconnected']}  ·  成功恢复 {totals['recovered']}  ·  最大重连次数 {totals['maximum']}")
                since=datetime.fromtimestamp(totals['recording_since']).strftime("%Y-%m-%d %H:%M") if totals['recording_since'] else "本次启用"
                self.period_stats.set(f"近24小时断连 {totals['day']} 次  ·  近7天 {totals['week']} 次  ·  近30天 {totals['month']} 次\n最早现存记录 {since}；含旧版明确记录，缺失时段未计入")
                for key,var in self.metric_vars.items():var.set(str(totals[key]))
                for key,var in self.recent_vars.items():var.set(str(totals[key])+" 次")
                self.coverage_tip.set(f"最早现存记录 {since}。含旧版明确记录；监控关闭期间不推断网络状态。")
                rows=self.ledger.outage_timeline()
                if rows:
                    row=rows[0];began=datetime.fromtimestamp(row['start']).strftime("%m月%d日 %H:%M")
                    end="监控关闭期间，恢复时间未记录" if row.get('missing_recovery') else (datetime.fromtimestamp(row['end']).strftime("%H:%M 已恢复") if row['end'] is not None else "尚未恢复")
                    self.home_last_event.set(f"{began}  →  {end}   ·   重连尝试 {row['attempts']} 次")
                else:self.home_last_event.set("现存记录中暂无确认的断连事件")
                if getattr(self,'api_handoff',False):badge,fg,color='接口操作中','#FFF3DF','#AE741C'
                elif not self.busy():badge,fg,color="监控已关闭","#EFF2F7","#7B879B"
                elif s['paused']:badge,fg,color="登录已暂停","#FFF3DF","#AE741C"
                elif self.offline:badge,fg,color="连接中断","#FCECEC","#D14D4D"
                else:badge,fg,color="监控进行中","#E7F4EC","#258654"
                self.badge_text.set(badge);self.badge.configure(fg_color=fg,text_color=color)
                if self.run_session:
                    when=datetime.fromtimestamp(self.run_session.last_heartbeat).strftime('%H:%M:%S')
                    self.health_text.set('实时记录 · 最后程序心跳 '+when)
                    if self.run_session.failed.is_set():self.persistence_failed()
                self.last_stats_refresh=time.monotonic()
                if getattr(self,'current_view','')=='api':self.api_panel.refresh()
        except Exception as exc:
            self.record_exception(type(exc),exc.__traceback__,'状态读取或显示异常')
        # Read committed history periodically, independent of transient UI queue
        # messages. Reopening a page also reads SQLite and resets to the latest.
        if logs_dirty or time.monotonic()-self.last_history_refresh>=3:
            self.refresh_logs(quiet=True);self.refresh_timeline();self.refresh_axis()
            if getattr(self,'current_view','')=='evidence':self.evidence_panel.refresh()
            self.last_history_refresh=time.monotonic()

    def all_dates(self):
        self.date_start.set("");self.date_end.set("");self.refresh_logs()

    def refresh_logs(self,quiet=False):
        try:
            first=self.date_start.get().strip();last=self.date_end.get().strip()
            start=datetime.strptime(first,"%Y-%m-%d").timestamp() if first else None
            end=(datetime.strptime(last,"%Y-%m-%d")+timedelta(days=1)).timestamp() if last else None
            if start is not None and end is not None and start>=end:raise ValueError()
            rows=self.ledger.query_events(start,end,self.offline_only.get())
        except ValueError:
            if not quiet:messagebox.showinfo(TITLE,"日期请填写 YYYY-MM-DD，结束日期须不早于开始日期。可留空表示不限。")
            return
        except Exception:
            if not quiet:messagebox.showerror(TITLE,"日志暂时不可读取。")
            return
        labels={"action":"动作步骤","preview_error":"预览异常","disconnected":"断网","recovered":"恢复","retry":"重连","info":"记录",
                "legacy":"旧版","legacy_attempt":"旧版重连","coverage_gap":"监控关闭期间","recording_started":"开始记录",
                "monitor_started":"监控开启","monitor_stopped":"监控关闭期间","paused":"暂停","program_start":"程序启动","wifi":"WiFi 切换","service_check":"运营商核实","service_correction":"运营商纠正","api":"API 操作",
                'program_exit':'正常退出','crash':'上次异常退出','error':'运行异常','retry_result':'重连结果','network_check':'联网检测','diagnostic':'错误诊断','recording':'重连录屏','storage':'数据位置','recovered_text':'恢复的原运行日志'}
        text="\n".join(datetime.fromtimestamp(ts).strftime("[%Y-%m-%d %H:%M:%S] ")+
                       "["+labels.get(kind,kind)+"] "+message for ts,kind,offline,message in rows)
        self.logbox.configure(state="normal");self.logbox.delete("1.0","end")
        self.logbox.insert("end",text or "当前条件下没有日志。")
        self.logbox.see("end");self.logbox.configure(state="disabled")
        self.log_count.set(f"共 {len(rows)} 条  ·  日期按本机时间，结束日期包含当天  ·  断网筛选保留断网确认、重连与暂停等断网期间记录")

    def refresh_timeline(self):
        periods={"近24小时":1,"近7天":7,"近30天":30}
        days=periods.get(self.timeline_period.get())
        start=time.time()-days*86400 if days else None
        try:rows=self.ledger.outage_timeline(start)
        except Exception:
            self.timeline_count.set("时间线暂不可读取");return
        self.timeline_tree.delete(*self.timeline_tree.get_children())
        for index,row in enumerate(rows):
            began=datetime.fromtimestamp(row['start']).strftime("%Y-%m-%d %H:%M:%S")
            if row.get('missing_recovery'):
                recovered="监控关闭期间";duration="未监控，不统计"
            else:
                recovered=datetime.fromtimestamp(row['end']).strftime("%Y-%m-%d %H:%M:%S") if row['end'] is not None else "尚未恢复"
                seconds=int(row['duration']);hours,seconds=divmod(seconds,3600);minutes,seconds=divmod(seconds,60)
                duration=f"{hours}小时{minutes}分{seconds}秒"
                if row['end'] is None:duration+="（持续中）"
            self.timeline_tree.insert("","end",values=(began,recovered,duration,row['attempts']),tags=('alternate',) if index%2 else ())
        self.timeline_count.set(f"共 {len(rows)} 次断连")

    def open_diagnostics(self):
        self.show_view('evidence')

    def focus_latest_outage(self):
        self.refresh_axis(reset=True)
        y=getattr(self,'latest_outage_y',None)
        if y is not None:
            height=float(self.axis_canvas.cget('scrollregion').split()[-1])
            self.axis_canvas.yview_moveto(max(0,(y-12)/height))

    def refresh_axis(self,reset=False):
        periods={"近24小时":1,"近7天":7,"近30天":30}
        days=periods.get(self.axis_period.get())
        try:rows=self.ledger.axis_items(time.time()-days*86400 if days else None,self.axis_attempts.get())
        except Exception:
            self.axis_count.set("时间轴暂不可读");return
        only_outages=hasattr(self,'axis_only_outages') and self.axis_only_outages.get()
        if only_outages:rows=[row for row in rows if row['kind']=='outage']
        latest=self.ledger.outage_timeline()
        self.axis_latest.set(('最近断连：'+datetime.fromtimestamp(latest[0]['start']).strftime('%Y-%m-%d %H:%M:%S')+'  ·  点击定位') if latest else '暂无已确认断连')
        if getattr(self,'current_view','home')!='axis':return
        old_view=self.axis_canvas.yview()
        previous=getattr(self,'axis_filter',None)
        selected=(self.axis_period.get(),self.axis_attempts.get(),only_outages)
        reset=reset or previous!=selected
        self.axis_filter=selected
        self.latest_outage_y=None
        canvas=self.axis_canvas;canvas.delete("all")
        width=max(700,canvas.winfo_width());height=max(100,len(rows)*112+30)
        canvas.create_line(28,14,28,height-14,fill="#CBD5E1",width=3)
        colors={'outage':('#FFF1F0','#DC2626'),'off':('#F1F3F5','#64748B'),
                'recovered':('#EAF7EF','#16803D'),'paused':('#FFF7DB','#B77900'),
                'crash':('#FFF1F0','#DC2626'),'error':('#FFF1F0','#DC2626')}
        for i,row in enumerate(rows):
            y=16+i*112;fill,accent=colors.get(row['kind'],('#EFF6FF','#2563EB'))
            if row['kind']=='outage' and self.latest_outage_y is None:self.latest_outage_y=y
            canvas.create_oval(21,y+15,35,y+29,fill=accent,outline="white",width=2)
            x1,x2,y1,y2,r=50,width-16,y,y+98,12
            canvas.create_polygon(x1+r,y1,x2-r,y1,x2,y1,x2,y1+r,x2,y2-r,x2,y2,
                                  x2-r,y2,x1+r,y2,x1,y2,x1,y2-r,x1,y1+r,x1,y1,
                                  smooth=True,fill=fill,outline="#E2E8F0")
            canvas.create_text(66,y+17,anchor="w",text=row['title'],fill=accent,font=("Microsoft YaHei UI",11,"bold"))
            began=datetime.fromtimestamp(row['start']).strftime("%Y-%m-%d %H:%M:%S")
            if row['missing']:when=began+" → 监控关闭期间（恢复时间未记录）"
            elif row['end']==row['start']:when=began
            else:
                end=datetime.fromtimestamp(row['end']).strftime("%Y-%m-%d %H:%M:%S") if row['end'] is not None else ("尚未开启监控" if row['kind']=='off' else "尚未恢复")
                when=began+" → "+end
            canvas.create_text(66,y+42,anchor="w",text=when,fill="#172B4D",font=("Consolas",10))
            detail=row['detail']
            if len(detail)>140:detail=detail[:137]+"…"
            canvas.create_text(66,y+66,anchor="nw",text=detail,fill="#5E6C84",font=("Microsoft YaHei UI",9),width=width-100)
        if not rows:canvas.create_text(65,35,anchor="w",text="当前范围内没有事件。",fill="#64748B")
        canvas.configure(scrollregion=(0,0,width,height))
        canvas.yview_moveto(0 if reset or not old_view or old_view[0]<.01 else old_view[0])
        self.axis_count.set(f"共 {len(rows)} 个事件 / 时段")

    def refresh_buttons(self):
        if not self.busy() and not self.closing:
            self.start_btn.configure(state="normal");self.stop_btn.configure(state="disabled")

    def api_main_call(self,call):
        """The ONLY API entry into Tk; called by the existing UI queue drain."""
        if call.get('cancelled') or self.closing:
            call['error']='程序关闭或操作已取消';call['ready'].set();return
        try:
            op=call['op'];p=call['params']
            if op=='cooperate_begin':
                self.api_handoff=True
                self.set_status('接口操作自动协调 · 软件监测、日志和状态查询继续运行')
            elif op=='cooperate_end':
                self.api_handoff=False
                if p.get('resume') and self.cfg.get('monitor_enabled',True) and not self.busy():self.start()
                else:self.set_status('本轮接口操作已结束 · '+('软件持续监测网络' if self.busy() else '监控保持关闭'))
            elif op=='start':self.start()
            elif op=='stop':self.stop_monitor()
            elif op=='show':self.root.deiconify();self.root.lift()
            elif op=='hide':self.root.withdraw() if self.tray else self.root.iconify()
            elif op=='window_handle':
                import ctypes
                call['result']={'hwnd':ctypes.windll.user32.GetAncestor(self.root.winfo_id(),2)}
            elif op=='settings':
                if self.busy() and ({'user','password'} & set(p)):raise RuntimeError('修改账号密码前请先停止监控；其他设置可自动协调')
                cfg=dict(self.cfg,**p)
                if 'autostart' in p:set_startup(cfg['autostart'])
                save_settings(self.folder,cfg);self.cfg=cfg
                self.ledger=Ledger(self.folder/'safety.db',cfg.get('user',''))
                if self.run_session:self.run_session.attach(self.ledger)
                self.offline=self.ledger.connection_state()==-1
                self.user.set(cfg.get('user',''));self.password.set(cfg.get('password',''));self.service.set(cfg.get('service','中国电信'))
                self.prefer_wifi.set(cfg.get('prefer_wifi',True));self.auto_correct_service.set(cfg.get('auto_correct_service',True));self.auto.set(cfg.get('autostart',True))
                self.wifi_panel.items=cfg.get('wifi_list',[]);self.wifi_panel.render();self.next_service_check=0
                self.update_network_status(self.network_snapshot);self.log('API 设置已加密保存；认证限额未变',kind='api')
                call['result']=self.api.public_settings()
            else:raise RuntimeError('不支持的界面操作')
            call.setdefault('result',{'completed':True})
        except Exception as exc:call['error']=type(exc).__name__+'；界面操作未完成'
        finally:call['ready'].set()


def recover_tun_on_startup(folder,logger):
    if not (Path(folder)/'tun-restore.json').exists():return True
    from proxy_guard import TunLease
    def action(label,result,**kw):logger.info(label+'：'+result+'；'+kw.get('detail',''))
    return TunLease(folder,action).restore()


def main():
    if '--api-selftest' in sys.argv:
        from api_selftest import run
        run(Path(sys.argv[sys.argv.index('--api-selftest')+1]));return
    if '--network-selftest' in sys.argv:
        from network_status import wlan_snapshot,interface_counters,RateSampler
        sampler=RateSampler();state=wlan_snapshot(True);rows=interface_counters()
        row=next((r for r in rows if r['interface']==state['interface']),rows[0] if rows else None)
        sampler.sample(row,time.monotonic());time.sleep(.3)
        newer=interface_counters();row=next((r for r in newer if row and r['interface']==row['interface']),None)
        state['down'],state['up']=sampler.sample(row,time.monotonic())
        Path(sys.argv[sys.argv.index('--network-selftest')+1]).write_text(json.dumps(state,ensure_ascii=False),encoding='utf-8')
        return
    if "--ocr-selftest" in sys.argv:
        idx=sys.argv.index("--ocr-selftest")
        answer=LocalOCR().recognize(Path(sys.argv[idx+1]).read_bytes())
        out=Path(sys.argv[idx+2]);out.write_text(json.dumps({"recognized":bool(answer),"length":len(answer)}),encoding="utf-8")
        return
    if '--export-state' in sys.argv:
        from storage import prepare_storage,export_state
        folder=data_dir()
        if not (folder/'safety.db').exists():prepare_storage(folder)
        export_state(folder,Path(sys.argv[sys.argv.index('--export-state')+1]));return
    smoke="--smoke-test" in sys.argv
    lock=InstanceLock()
    if not smoke and not lock.acquire():
        if wake_existing():
            return
        ctypes_message("已有新版或旧版校园网监控运行，请退出旧版后再打开。\n不会启动第二份监控。")
        return
    app=None;run=None;logger=None;fault_file=None
    previous_thread_hook=threading.excepthook
    try:
        folder=data_dir(test=smoke)
        if smoke and not os.environ.get('YSU_V3_DATA_DIR'):
            raise ValueError('界面自检必须指定隔离数据目录')
        if not smoke:
            from storage import prepare_storage
            prepare_storage(folder)
        from media import recover_recordings
        recover_recordings(folder)
        logger=setup_logging(folder)
        logger.info(f'v{VERSION} 进程启动；准备加载历史与界面')
        # This durable marker predates Tk creation, legacy import and OCR.
        run=RunSession(folder/'safety.db',VERSION)
        run.start_heartbeat()
        # Restore an interrupted TUN suspension even if monitoring was disabled.
        if not smoke:
            recover_tun_on_startup(folder,logger)
            from api_runtime import recover_api_tun
            recover_api_tun(folder,logger)
        if not smoke:
            fault_file=open(folder/'native-crash.log','ab',buffering=0)
            faulthandler.enable(file=fault_file,all_threads=True)
        root=tk.Tk()
        app=App.__new__(App)
        app.__init__(root,folder=folder,smoke=smoke,run=run,logger=logger)
        def thread_exception(args):
            app.record_exception(args.exc_type,args.exc_traceback,'后台线程异常')
        threading.excepthook=thread_exception
        root.mainloop()
        if not app.closing or app.busy():raise RuntimeError('窗口循环意外结束')
        logger.info('退出流程完成，准备提交正常退出标记')
        run.clean_exit()
        logger.info('程序正常退出；退出标记与日志已同步保存')
    except Exception as exc:
        if app and hasattr(app,'ledger'):
            app.record_exception(type(exc),exc.__traceback__,'主程序异常')
        if logger:
            try:logger.error(f'v{VERSION} 主程序异常：'+type(exc).__name__+'；未写正常退出标记')
            except Exception:pass
        if not app or not hasattr(app,'ledger'):
            try:
                ref=Diagnostics(folder).no_page('startup','启动未完成；下次启动检查退出标记','主程序启动',exc)
                if logger:logger.error('启动诊断：'+ref)
            except Exception:pass
        if run:
            try:run.record_error(type(exc).__name__)
            except Exception:pass
        if smoke:raise
        if '--tray' not in sys.argv:
            ctypes_message('程序遇到异常，已停止自动登录并保存诊断记录。\n下次启动会记录上次异常退出。\n错误类型：'+type(exc).__name__)
    finally:
        if app and hasattr(app,'stop'):
            app.stop.set()
            if getattr(app,'api',None):
                app.api.request_shutdown()
                if app.api.thread:app.api.thread.join(20)
            if getattr(app,'worker',None) and app.worker.is_alive():app.worker.join(15)
            if getattr(app,'telemetry',None):
                app.telemetry.stop.set();app.telemetry.thread.join(3)
        if run:run.stop_heartbeat()
        threading.excepthook=previous_thread_hook
        if fault_file:
            faulthandler.disable();fault_file.close()
        if logger:
            for handler in logger.handlers[:]:handler.close();logger.removeHandler(handler)
        if not smoke:lock.release()


def ctypes_message(text):
    import ctypes
    ctypes.windll.user32.MessageBoxW(None,text,TITLE,0x10)


def wake_existing():
    import ctypes
    from ctypes import wintypes
    user=ctypes.WinDLL("user32",use_last_error=True)
    user.FindWindowW.argtypes=(wintypes.LPCWSTR,wintypes.LPCWSTR)
    user.FindWindowW.restype=wintypes.HWND
    user.ShowWindow.argtypes=(wintypes.HWND,ctypes.c_int)
    user.SetForegroundWindow.argtypes=(wintypes.HWND,)
    hwnd=user.FindWindowW(None,TITLE) or user.FindWindowW(None,'校园网自动重连 v3.5') or user.FindWindowW(None,'校园网自动重连 v3.4') or user.FindWindowW(None,'校园网自动重连 v3.2')
    if hwnd:
        user.ShowWindow(hwnd,9);user.SetForegroundWindow(hwnd)
        return True
    return False


if __name__=="__main__":
    main()
