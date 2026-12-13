"""Exactly one reserved login attempt. No inner retry loops for credentials."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
import io
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlparse, parse_qs

from network import (AUTH_HOSTS, OFFICIAL_PORTAL, PORTAL, PORTAL_APP, PORTAL_BOUNCE_HOSTS,
                     REDIRECT_ENTRY, trusted_auth, school_http_upgrade, probe)
from safety import Cancelled, SubmitGate, check_cancel, protect
from diagnostics import Diagnostics, safe_url, exception_info

ERROR_SELECTORS = "#showErrorTip:visible,#showWarnTip:visible,.item-error-tip:visible,.form-error:visible,.el-message--error:visible,.ant-message-error:visible"
SERVICE_SWITCH_WAIT=15


def error_kind(text):
    text = re.sub(r"\s+", "", text).lower()
    if re.search(r"冻结|锁定|被锁|已锁|频繁|频率|次数过多|尝试过多|次数超|限制登录|禁止登录|账号异常|账户异常|accountlocked|toomany|429", text):
        return "locked"
    if re.search(r"密码.{0,10}(错误|不正确|无效)|用户名或密码|账号或密码|账户或密码|无此用户|用户名?不存在|账号不存在|账号未激活|账户未激活|badcredentials|invalidpassword", text):
        return "password"
    if re.search(r"验证码.{0,10}(错误|不正确|无效|失效|过期|为空)|请输入验证码|captcha.{0,20}(error|invalid)", text):
        return "captcha"
    return "other" if text else ""


@dataclass
class Result:
    kind: str
    detail: str
    pause: bool = False
    diagnostic: str = ''
    service: str = ''


def confirmed_service(text):
    # Read an explicit CURRENT service field only. A page listing all four
    # choices is not evidence that any particular carrier is in use.
    matches=re.findall(r'(?:当前(?:网络)?服务|已连接服务|当前运营商|认证运营商|我的运营商)\s*[:：]?\s*(中国电信|校园网|中国移动|中国联通)',text)
    return matches[0] if matches and len(set(matches))==1 else ''


def remember_requested(raw):
    import json
    try:
        data=json.loads(raw or '{}')
        return isinstance(data,dict) and data.get('rememberService') is True
    except (ValueError,TypeError):
        return parse_qs(raw or '').get('rememberService')==['true']


class LocalOCR:
    def __init__(self):
        self.models = None
        self.lock = threading.Lock()

    def recognize(self, png):
        # Local ONNX inference only. No remote OCR and no uploads.
        with self.lock:
            if self.models is None:
                import ddddocr
                self.models = [ddddocr.DdddOcr(show_ad=False),
                               ddddocr.DdddOcr(show_ad=False, beta=True)]
            from PIL import Image
            im = Image.open(io.BytesIO(png)).convert("RGB")
            if im.width < 20 or im.height < 10 or im.width > 1000 or im.height > 500:
                return ""
            variants = [png]
            buf = io.BytesIO()
            im.resize((im.width*2, im.height*2)).save(buf, format="PNG")
            variants.append(buf.getvalue())
            votes = []
            for model in self.models:
                for data in variants:
                    answer = model.classification(data).strip()
                    if re.fullmatch(r"[A-Za-z0-9]{4}", answer):
                        votes.append(answer)
            # At least two agreeing results; do not guess if tied.
            counts = Counter(v.casefold() for v in votes)
            ranking = counts.most_common()
            if not ranking or ranking[0][1] < 2 or (len(ranking)>1 and ranking[0][1] == ranking[1][1]):
                return ""
            return next(v for v in votes if v.casefold() == ranking[0][0])


def credential_request(method, url, post_data):
    if method not in ("POST", "PUT", "PATCH", "GET"):
        return False
    u = urlparse(url)
    body = (post_data or "").lower()
    query = u.query.lower()
    keys = set(parse_qs(body, keep_blank_values=True)) | set(parse_qs(query, keep_blank_values=True))
    return bool(keys & {"password", "passwordtext", "saltpassword", "user_password", "passwd", "userpassword"}
                or re.search(r'"(?:password|passwd|userpassword)"\s*:', body)
                or (method == "POST" and "/authserver/login" in u.path))


class Portal:
    def __init__(self, root, cfg, stop, log, ocr=None, attempt_id=None, recording=None, trace=None):
        self.root, self.cfg, self.stop, self.log = Path(root), cfg, stop, log
        self.ocr = ocr or LocalOCR()
        self.gate = SubmitGate(stop)
        self.service_gate = SubmitGate(stop)
        self.switch_gate = SubmitGate(stop)
        self.switch_armed=False
        self.post_armed = False
        self.route_rejected = False
        self.diagnostics=Diagnostics(root,cfg,attempt_id)
        self.stage='启动认证浏览器'
        self.network=[]
        self.cause=None
        self.recording=recording
        self.trace=trace

    def action(self,label,result='进行中',**kw):
        if self.trace:return self.trace.event(label,result,**kw)
        self.log('动作：'+label+'；'+result)

    async def navigate(self,page,url,label):
        began=time.monotonic();self.action(label,'开始',url=url)
        try:
            response=await page.goto(url,wait_until='domcontentloaded',timeout=12000)
        except Exception as exc:
            self.action(label,'失败',url=url,error=exc,elapsed=time.monotonic()-began);raise
        self.action(label,'完成',url=page.url,detail='HTTP '+str(response.status) if response else '页面已加载',elapsed=time.monotonic()-began)
        return response

    async def online_check(self,label):
        self.action(label,'开始');state=await asyncio.to_thread(probe)
        for check in getattr(state,'checks',()):self.action('外网探测请求','完成',detail=check)
        self.action(label,'在线' if state.online else '仍不可达',detail=state.detail)
        return state.online

    async def finish_recording(self,result):
        if self.recording and (result.pause or result.kind=='success'):
            await self.recording.finish('联网成功' if result.kind=='success' else '软件停止自动尝试：'+result.detail)
        return result

    def network_event(self,req,status=None):
        self.network.append(dict(url=safe_url(req.url),status=status,
                            failure=(exception_info(Exception(req.failure or ''))['codes'] if status is None else [])))
        self.network=self.network[-30:]
        self.action('页面网络请求','失败',url=req.url,detail='HTTP '+str(status) if status else req.method,
                    error=Exception(req.failure or '') if status is None else None)

    async def evidence(self,page,result,exc=None):
        if result.kind=='success':return result
        try:
            result.diagnostic=await self.diagnostics.capture(page,result.kind,result.detail,
                                      self.stage,exc or self.cause,self.network)
            self.log('错误诊断已保存：'+result.diagnostic,kind='diagnostic')
            self.action('保存错误截图与诊断','完成',detail=result.diagnostic)
        except Exception as save_exc:
            self.log('错误诊断保存失败：'+type(save_exc).__name__+'；请检查磁盘与权限',kind='error')
        return result

    async def sleep(self, seconds):
        end = time.monotonic()+seconds
        while time.monotonic() < end:
            check_cancel(self.stop)
            if self.recording:self.recording.stage=self.stage
            await asyncio.sleep(min(.2, max(0, end-time.monotonic())))

    async def guard_route(self, route):
        req = route.request
        if self.cfg.get('use_official_entry') and req.resource_type=='document' and not trusted_auth(req.url):
            self.action('认证页面跳转','拦截',url=req.url,detail='目标不在学校 HTTPS 认证域名内')
            await route.abort('blockedbyclient')
            return
        if credential_request(req.method, req.url, req.post_data):
            if (not trusted_auth(req.url) or not self.post_armed or not self.gate.take()):
                self.route_rejected = True
                self.log("已拦截未授权、重复或停止后的凭据提交")
                await route.abort()
                return
            self.log("本次唯一账号密码请求已放行")
            self.action('账号密码请求安全检查','放行一次',url=req.url)
        # The portal may exchange an existing CAS ticket without resending a password.
        # Allow that service step once, independently of the one-password gate.
        elif req.method == 'POST' and urlparse(req.url).path=='/eportal/network/setService':
            if (not trusted_auth(req.url) or urlparse(req.url).hostname!='auth1.ysu.edu.cn' or
                    not self.switch_armed or not remember_requested(req.post_data) or not self.switch_gate.take()):
                self.route_rejected=True
                self.action('服务切换请求安全检查','拦截',detail='未授权、重复或未携带记住上网选择标记，不提交切换')
                await route.abort();return
            self.action('服务切换请求安全检查','放行一次',url=req.url,detail='请求已确认记住本设备的上网选择')
        elif req.method == "POST" and (urlparse(req.url).hostname in AUTH_HOSTS):
            if re.search(r"/login(?:\b|/)|[?&]method=login|/auth(?:enticate)?(?:\b|/)", req.url, re.I):
                if not trusted_auth(req.url) or urlparse(req.url).hostname != "auth1.ysu.edu.cn" or not self.service_gate.take():
                    self.route_rejected = True
                    self.log("已拦截重复或异常的网络服务认证")
                    await route.abort()
                    return
        if self.stop.is_set() and (req.method != "GET" or credential_request(req.method,req.url,req.post_data)):
            await route.abort()
            return
        await route.fallback()

    async def visible_errors(self, page):
        try:
            return " ".join(await page.locator(ERROR_SELECTORS).all_inner_texts())
        except Exception:
            return ""

    async def fill_form(self, page):
        self.stage='检查登录表单与验证码'
        check_cancel(self.stop)
        if not trusted_auth(page.url):
            return Result("untrusted", "认证域名或 HTTPS 不符合预期，已暂停", True)
        account = page.locator("#username:visible,input[name=username]:visible").first
        password = page.locator("input[type=password]:visible").first
        if await account.count() == 0 or await password.count() == 0:
            return Result("layout", "登录页结构变化，已暂停，请人工登录", True)
        self.action('填写登录表单','开始',detail='不记录账号、密码或验证码内容')
        await account.fill(self.cfg["user"], timeout=2000)
        await account.press("Tab", timeout=2000)
        # The school's username blur handler checks whether a CAPTCHA is required.
        try:
            await page.wait_for_function("typeof jQuery === 'undefined' || jQuery.active === 0", timeout=6000)
        except Exception as exc:
            self.cause=exc
            return Result("server", "验证码状态检查未完成，已暂停避免盲目提交", True)
        await self.sleep(1)
        warning = error_kind(await self.visible_errors(page))
        if warning in ("locked", "password"):
            return Result(warning, "学校提示账号受限或凭据错误，已停止自动登录", True)
        await password.evaluate("el => el.removeAttribute('readonly')")
        await password.fill(self.cfg["password"], timeout=2000)
        self.action('填写账号密码','完成',detail='仅填写学校 HTTPS 页面')
        cap = page.locator("#captcha:visible,input[name=captcha]:visible,input[name=captchaResponse]:visible").first
        if await cap.count():
            image = page.locator("#captchaImg:visible,img[src*='getCaptcha']:visible").first
            if not await image.count():
                return Result("captcha_manual", "验证码图片定位失败，已转人工", True)
            try:
                self.action('本地验证码识别','开始')
                await image.evaluate("img => img.decode()")
                png = await image.screenshot(timeout=3000)
                answer = await asyncio.to_thread(self.ocr.recognize, png)
            except Exception as exc:
                self.cause=exc
                return Result("captcha_manual", "本地验证码识别不可用，已转人工", True)
            check_cancel(self.stop)
            if not answer:
                self.action('本地验证码识别','不确定',detail='识别结果不一致，未提交登录')
                return Result("captcha_manual", "验证码识别结果不一致，已转人工，未提交密码", True)
            await cap.fill(answer, timeout=2000)
            self.log("验证码已在本机识别并填写（不记录图片或识别内容）")
            self.action('本地验证码识别与填写','完成',detail='未记录识别内容')
        elif await page.locator(".geetest_panel:visible,.nc-container:visible,.captcha-slider:visible").count():
            return Result("captcha_manual", "出现交互验证码，已转人工", True)
        remember = page.locator("#rememberMe:visible").first
        if await remember.count():
            await remember.check(timeout=1500)
        submit = page.locator("#login_submit:visible,button[type=submit]:visible,input[type=submit]:visible").first
        if not await submit.count():
            return Result("layout", "找不到明确的登录按钮，已暂停", True)
        check_cancel(self.stop)
        self.post_armed = True
        self.stage='提交一次凭据并等待认证结果'
        self.action('点击登录按钮','开始',detail='本次只允许点击一次')
        await submit.click(timeout=4000, no_wait_after=True)
        self.action('点击登录按钮','完成')
        self.log("已执行本次唯一登录点击，等待结果")
        return None

    async def run(self):
        from proxy_guard import TunLease,owned_call
        lease=TunLease(self.root,self.action)
        result=None
        try:
            check_cancel(self.stop)
            await owned_call(lease.acquire)
            check_cancel(self.stop)
            if not self.cfg.get('correct_service') and await self.online_check('认证前外网复查'):
                result=await self.finish_recording(Result('success','切换网络路径后外网已恢复，无须提交认证'))
            else:result=await self._run_browser()
        except (Cancelled,asyncio.CancelledError):raise
        except Exception as exc:
            result=await self.finish_recording(Result('proxy_error','网络恢复准备失败，本次未重复提交认证；按冷却间隔重试'))
            result=await self.evidence(None,result,exc)
        finally:
            restored=await owned_call(lease.restore)
            if not restored:self.log('Clash TUN 恢复未确认，恢复标记已保留；下次监控重试恢复',kind='error')
        if result:self.action('本次重连结束',result.kind,detail=result.detail)
        return result

    async def _run_browser(self):
        import json
        session = self.root / "browser-state.dat"
        browser=None;page=None
        try:
            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                try:
                    visible=bool(self.recording and self.recording.active)
                    self.action('启动独立认证浏览器','开始',detail='可见录制' if visible else '后台执行')
                    browser = await pw.chromium.launch(channel="msedge", headless=not visible,
                                                args=["--no-proxy-server"], timeout=12000)
                    kwargs = dict(locale="zh-CN", viewport={"width":1280,"height":800},
                          service_workers="block")
                    if session.exists() and not self.cfg.get('use_official_entry'):
                        kwargs["storage_state"] = json.loads(protect(session.read_bytes(), decrypt=True))
                    ctx = await browser.new_context(**kwargs)
                    await ctx.route("**/*", self.guard_route)
                    page = await ctx.new_page()
                    self.action('启动独立认证浏览器','完成')
                    if self.recording:
                        await self.recording.attach(page)
                    page.set_default_timeout(3000)
                    page.on("dialog", lambda dialog: dialog.dismiss())
                    page.on('requestfailed',lambda req:self.network_event(req))
                    page.on('response',lambda res:self.network_event(res.request,res.status) if res.status>=400 else None)
                    page.on('framenavigated',lambda frame:self.action('认证页面跳转','完成',url=frame.url) if frame==page.main_frame else None)
                    try:
                        entry=(OFFICIAL_PORTAL if self.cfg.get('use_official_entry')
                               else PORTAL if (self.cfg.get('correct_service') or self.cfg.get('use_portal_entry'))
                               else REDIRECT_ENTRY)
                        if self.cfg.get('use_portal_app'):entry=PORTAL_APP
                        result=await self.drive(page,ctx,session,entry)
                    except (Cancelled,asyncio.CancelledError):raise
                    except Exception as exc:
                        self.action('认证页面流程','失败',error=exc,detail=self.stage)
                        codes=exception_info(exc)['codes']
                        transient=any(c in ('net::ERR_EMPTY_RESPONSE','net::ERR_CONNECTION_TIMED_OUT','net::ERR_CONNECTION_RESET','net::ERR_CONNECTION_REFUSED','net::ERR_NAME_NOT_RESOLVED','net::ERR_INTERNET_DISCONNECTED') for c in codes)
                        before_auth=not (self.post_armed or self.switch_armed or self.gate.sent or self.service_gate.sent or self.switch_gate.sent)
                        if before_auth and self.cfg.get('use_official_entry') and 'net::ERR_BLOCKED_BY_CLIENT' in codes:
                            return await self.evidence(page,Result('entry_redirect','官方入口仍有未识别跳转；按冷却间隔复查'),exc)
                        result=await self.finish_recording(Result('entry_network' if transient and before_auth else 'exception',
                            '认证入口临时网络错误，尚未提交登录；按冷却间隔重试' if transient and before_auth else '浏览器或认证页面异常，已暂停；请查看错误诊断',not (transient and before_auth)))
                        return await self.evidence(page,result,exc)
                    await self.finish_recording(result)
                    return await self.evidence(page,result)
                except (Cancelled,asyncio.CancelledError):raise
                except Exception as exc:
                    result=await self.finish_recording(Result('exception','浏览器启动或认证准备异常，已暂停；请查看错误诊断',True))
                    return await self.evidence(page,result,exc)
                finally:
                    if self.recording and page:
                        await self.recording.detach(page)
                        self.recording.stage='本次尝试结束，等待下一次重连或外网恢复'
                    if browser:
                        try:
                            await browser.close();self.action('关闭独立认证浏览器','完成')
                        except Exception as exc:
                            self.log('认证浏览器关闭异常：'+type(exc).__name__,kind='error')
        except (Cancelled,asyncio.CancelledError):raise
        except Exception as exc:
            result=await self.finish_recording(Result('exception','浏览器组件异常，已暂停；请查看错误诊断',True))
            return await self.evidence(None,result,exc)

    async def drive(self, page, ctx, session, entry_url=REDIRECT_ENTRY):
        check_cancel(self.stop)
        portal_fallback_used = entry_url in (PORTAL, OFFICIAL_PORTAL, PORTAL_APP)
        self.stage='访问学校认证入口' if portal_fallback_used else '访问网络重定向入口'
        entry_label=('打开学校官方 HTTPS 入口' if entry_url in (OFFICIAL_PORTAL, PORTAL_APP)
                     else '打开学校固定认证入口' if entry_url==PORTAL
                     else '打开联网重定向入口')
        try:
            await self.navigate(page,entry_url,entry_label)
        except Exception:
            if portal_fallback_used:raise
            check_cancel(self.stop)
            # Chromium can still be committing its error document after goto
            # rejects. Let that navigation settle before opening the fallback.
            try:
                await page.wait_for_load_state("load", timeout=2000)
            except Exception:
                pass
            check_cancel(self.stop)
            # Chromium can commit its internal error page after the load event.
            # Commit a local blank document before the one school fallback so
            # that late chrome-error navigation cannot interrupt that request.
            await self.navigate(page,'about:blank','结束失败的入口页面')
            portal_fallback_used = True
            self.stage='访问学校认证入口'
            if self.recording:self.recording.stage=self.stage
            self.log('网络重定向入口未能打开；本次改用学校固定认证入口一次')
            await self.navigate(page,PORTAL,'打开学校固定认证入口')
        # One password form submission and one operator selection per attempt.
        clicked = False
        account_tab_selected = False
        operator_confirmed = False
        remember_required = False
        operators = set()
        deadline = time.monotonic()+65
        settle_deadline = time.monotonic()+5
        switch_deadline=0
        redirect_host = urlparse(REDIRECT_ENTRY).hostname or ""
        while time.monotonic() < deadline:
            await self.sleep(.5)
            if any(step['status'] in (429,423) and trusted_auth(step['url']) for step in self.network):
                return Result('locked','学校返回限频或锁定，已停止自动登录',True)
            if self.route_rejected:
                return Result("blocked", "异常或重复认证请求已拦截，自动登录暂停", True)
            # A successful redirect can land on MSN. Decide the destination
            # BEFORE interpreting page text or looking for a password form.
            inspected_url=page.url
            host = urlparse(inspected_url).hostname or ""
            auth_started = clicked or bool(operators) or self.gate.sent or self.service_gate.sent
            if (not trusted_auth(inspected_url) and not auth_started and time.monotonic() < settle_deadline and
                    (host == redirect_host or host in PORTAL_BOUNCE_HOSTS or school_http_upgrade(inspected_url))):
                continue
            if not trusted_auth(inspected_url):
                if await self.online_check('重定向落地后检查外网'):
                    await self.save_session(ctx, session)
                    return Result("success", "外网已恢复，本轮结束")
                check_cancel(self.stop)
                if not portal_fallback_used and not auth_started:
                    portal_fallback_used = True
                    self.stage='重定向未进入学校页面，访问固定认证入口'
                    if self.recording:self.recording.stage=self.stage
                    self.log('重定向停留在非学校页面且外网仍不通；本次改用学校固定认证入口一次')
                    await self.navigate(page,PORTAL,'回退学校固定认证入口一次')
                    deadline = time.monotonic()+65
                    settle_deadline = time.monotonic()+5
                    continue
                if entry_url in (OFFICIAL_PORTAL,PORTAL_APP) and not auth_started:
                    return Result('entry_redirect','官方入口仍未进入学校 HTTPS 认证页；按冷却间隔复查')
                detail = ('固定认证入口也未进入学校认证页，已暂停并保留网络检测' if portal_fallback_used
                          else '认证流程已离开学校页面且外网仍不通，已暂停避免重复提交')
                return Result("untrusted", detail, True)
            errors = await self.visible_errors(page)
            if page.url!=inspected_url:continue
            kind = error_kind(errors)
            if kind in ("locked", "password"):
                return Result(kind, "学校提示账号受限或凭据错误，已停止自动登录", True)
            if clicked and kind == "captcha":
                return Result("captcha_wrong", "学校提示验证码错误；本次结束，按冷却间隔重试")
            if clicked and kind == "other" and errors.strip():
                return Result("unknown_error", "学校返回未识别错误，已暂停并转人工", True)
            text = await page.locator("body").inner_text(timeout=3000)
            if page.url!=inspected_url:continue
            if error_kind(text) == "locked":
                return Result("locked", "页面提示账号冻结或登录频繁，已停止自动登录", True)
            observed=confirmed_service(text) if trusted_auth(page.url) else ''
            successful=any(s in text for s in ('已成功连接网络','我要下线','认证成功'))
            if successful and observed and observed!=self.cfg.get('service','中国电信'):
                self.action('核实当前网络服务','与设置不一致',detail='学校页面：'+observed+'；目标：'+self.cfg.get('service','中国电信'))
                if entry_url==PORTAL_APP:
                    return Result('service_mismatch','门户已显示在线，当前运营商为'+observed+'；等待核实账号归属',True,service=observed)
                if switch_deadline:
                    if time.monotonic()<switch_deadline:continue
                    return Result('service_mismatch','服务已纠正一次，但学校仍显示'+observed+'；已停止重复切换',True,service=observed)
                if self.cfg.get('auto_correct_service',True):
                    if await self.change_service(page,self.cfg.get('service','中国电信')):
                        switch_deadline=time.monotonic()+SERVICE_SWITCH_WAIT;operators.add('service-correction');operator_confirmed=True
                        continue
                return Result('service_mismatch','学校当前服务为'+observed+'，未能安全完成服务纠正；已停止重复认证',True,service=observed)
            # Operator choice/confirmation is handled before a generic success
            # banner: that banner may be present in the service-selection shell.
            if host == "cer.ysu.edu.cn" and not account_tab_selected:
                account_tab_selected = True
                tab = page.get_by_text("账号登录", exact=True)
                for i in range(await tab.count()):
                    if await tab.nth(i).is_visible():
                        check_cancel(self.stop)
                        await tab.nth(i).click(timeout=2000)
                        await self.sleep(.3)
                        break
            if await page.locator("input[type=password]:visible").count():
                if not clicked:
                    result = await self.fill_form(page)
                    if result:
                        return result
                    clicked = True
                # Never refill or click again, even if the page reloads to the same form.
                continue
            op = self.cfg.get("service", "中国电信")
            if not operators and not observed and op in text and trusted_auth(page.url):
                self.stage='选择网络服务并等待确认'
                key = urlparse(page.url).path
                if key not in operators:
                    button = page.get_by_text(op, exact=True)
                    visible = [button.nth(i) for i in range(await button.count())
                               if await button.nth(i).is_visible()]
                    if len(visible) == 1:
                        check_cancel(self.stop)
                        remember_required = ('请选择服务' in text or 'serviceSelection' in key or
                                             bool(re.search(r'记住(?:本设备的|我的)上网选择',text)))
                        operators.add(key)
                        if len(operators) > 1:
                            return Result("operator", "运营商页面重复跳转，已暂停", True)
                        await visible[0].click(timeout=3000, no_wait_after=True)
                        self.action('选择网络服务','完成',detail=op)
                        self.log("已选择配置的网络服务，等待确认")
                        await self.sleep(.5)
                        continue
            if operators and not operator_confirmed and host == "auth1.ysu.edu.cn":
                if remember_required and (not successful or '请选择服务' in text):
                    if not await self.check_remember(page):
                        return Result('operator','服务选择页无法核实“记住本设备的上网选择”，已停止确认',True)
                    confirm=page.get_by_role('button',name=re.compile(r'^\s*确\s*定\s*$')).filter(visible=True)
                    if await confirm.count()==0:
                        confirm=page.get_by_text(re.compile(r'^\s*确\s*定\s*$')).filter(visible=True)
                    if await confirm.count()!=1 or not await confirm.is_enabled():
                        return Result('operator','服务选择页缺少唯一可用的确定按钮，已停止确认',True)
                    check_cancel(self.stop)
                    self.switch_armed=True
                    operator_confirmed=True
                    await confirm.click(timeout=3000,no_wait_after=True)
                    self.action('确认网络服务','完成',detail=op+'，已勾选记住本设备的上网选择')
                    continue
                for label in ("确 定", "确定", "好 的", "好的"):
                    button = page.get_by_text(label, exact=True)
                    for i in range(await button.count()):
                        if await button.nth(i).is_visible():
                            check_cancel(self.stop)
                            operator_confirmed = True
                            await button.nth(i).click(timeout=2000, no_wait_after=True)
                            self.action('确认网络服务','完成')
                            break
                    if operator_confirmed:
                        break
                if operator_confirmed:
                    await self.sleep(.5)
                    continue
            if successful:
                if await self.online_check('学校显示成功后复查外网'):
                    await self.save_session(ctx, session)
                    self.action('核实当前网络服务','已确认' if observed else '未回报',detail=observed or '不将目标设置当作当前服务')
                    return Result('success','认证与外网二次检查均成功',service=observed)
                return Result('upstream','门户显示已在线但外网不通，暂停登录以免重复认证',True,service=observed)
        return Result("timeout", "本次登录等待超时，不在本次流程内再次提交")

    async def check_remember(self,scope):
        label=re.compile(r'记住(?:本设备的|我的)上网选择')
        remember=scope.get_by_label(label)
        if await remember.count()!=1:
            remember=scope.locator('label').filter(has_text=label).locator('input[type=checkbox]')
        if await remember.count()!=1:
            self.action('勾选记住我的上网选择','失败',detail='未找到唯一选项')
            return False
        check_cancel(self.stop)
        await remember.check(timeout=2500)
        checked=await remember.is_checked()
        self.action('勾选记住我的上网选择','已核实' if checked else '失败')
        return checked

    async def change_service(self,page,target):
        """Use the school's More menu; never click the separate Logout action."""
        self.stage='更多 → 选择服务 → '+target
        check_cancel(self.stop)
        if not trusted_auth(page.url) or self.switch_armed:return False
        try:
            more=page.get_by_text('更多',exact=True)
            if await more.count()!=1 or not await more.is_visible():return False
            self.action('打开更多菜单','开始');await more.click(timeout=2000)
            select=page.get_by_text('选择服务',exact=True)
            await select.wait_for(state='visible',timeout=3000)
            if await select.count()!=1:return False
            await select.click(timeout=2000);self.action('打开选择服务','完成')
            modal=page.locator('.ant-modal:visible,[role=dialog]:visible').first
            await modal.wait_for(state='visible',timeout=4000)
            choice=modal.locator('.service-box').filter(has=page.get_by_text(target,exact=True))
            if await choice.count()!=1:return False
            check_cancel(self.stop);await choice.click(timeout=2000)
            self.action('在服务选择框中选择运营商','完成',detail=target)
            if not await self.check_remember(modal):return False
            confirm=modal.get_by_role('button',name=re.compile(r'^\s*确\s*定\s*$'))
            if await confirm.count()!=1 or not await confirm.is_visible():return False
            check_cancel(self.stop);self.switch_armed=True
            await confirm.click(timeout=3000,no_wait_after=True)
            self.action('确认纠正网络服务','完成',detail='本次只确认一次，等待学校返回当前运营商')
            return True
        except (Cancelled,asyncio.CancelledError):raise
        except Exception as exc:
            self.action('通过更多菜单纠正服务','失败',error=exc);self.cause=exc;return False

    async def save_session(self, ctx, session):
        import json
        import os
        state = await ctx.storage_state()
        temp = session.with_suffix(".new")
        temp.write_bytes(protect(json.dumps(state).encode("utf-8")))
        os.replace(temp, session)
