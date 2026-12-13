"""Direct probes, exact host validation, and conservative WiFi recovery."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
import http.client
import locale
import re
import socket
import ssl
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlparse, urlsplit, urlunsplit
import urllib.request

AUTH_HOSTS = frozenset(("auth1.ysu.edu.cn", "cer.ysu.edu.cn", "auth.ysu.edu.cn"))
PORTAL_BOUNCE_HOSTS = frozenset(("124.124.124.124",))
PROBES = (("https://www.baidu.com/", "baidu.com"),
          ("https://www.qq.com/", "qq.com"),
          ("http://connect.rom.miui.com/generate_204", "connect.rom.miui.com"))
PORTAL = "https://auth1.ysu.edu.cn/eportal/redirect.jsp"
OFFICIAL_PORTAL = "https://auth1.ysu.edu.cn/"
PORTAL_APP = "https://auth1.ysu.edu.cn/portal/"
REDIRECT_ENTRY = "http://www.msftconnecttest.com/redirect"


def host_matches(host, domain):
    return host == domain or host.endswith("." + domain)


def trusted_auth(url):
    try:
        u = urlparse(url)
        return (u.scheme == "https" and u.hostname in AUTH_HOSTS and
                u.username is None and u.password is None and u.port in (None, 443))
    except ValueError:
        return False


def school_http_upgrade(url):
    try:
        u = urlparse(url)
        return (u.scheme == "http" and u.hostname in AUTH_HOSTS and
                u.username is None and u.password is None and u.port in (None, 80))
    except ValueError:
        return False


def school_bounce_target(url):
    try:
        u = urlparse(url)
        return (u.scheme == "http" and u.hostname in PORTAL_BOUNCE_HOSTS and
                u.username is None and u.password is None and u.port in (None, 80))
    except ValueError:
        return False


def normalize_redirect_url(base_url, raw_target):
    """Resolve and percent-encode spaces/non-ASCII in redirect targets without allowing control chars."""
    raw = (raw_target or "").strip()
    if not raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return ""
    try:
        joined = urljoin(base_url, raw)
        parts = urlsplit(joined)
        if not parts.scheme or not parts.netloc:
            return ""
        path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
        query = quote(parts.query, safe="/?:@!$&'()*+,;=-._~%")
        fragment = quote(parts.fragment, safe="/?:@!$&'()*+,;=-._~%")
        return urlunsplit((parts.scheme, parts.netloc, path, query, fragment))
    except ValueError:
        return ""


def extract_client_redirect(body, base_url):
    """Extract a captive-portal JS or meta-refresh redirect from a bounded HTML body."""
    text = body.decode("utf-8", "ignore") if isinstance(body, (bytes, bytearray)) else (body or "")
    if not text:
        return ""
    patterns = (
        r"""\b(?:(?:top|self|window|document)(?:\.(?:top|self|window))*\.)?location(?:\.href)?\s*=\s*['"]([^'"]+)['"]""",
        r"""\b(?:(?:top|self|window|document)(?:\.(?:top|self|window))*\.)?location\.(?:replace|assign)\(\s*['"]([^'"]+)['"]\s*\)""",
        r"""<meta\b[^>]*http-equiv\s*=\s*['"]?refresh['"]?[^>]*content\s*=\s*['"][^'"]*?url\s*=\s*([^'">\s]+)""",
        r"""<meta\b[^>]*content\s*=\s*['"][^'"]*?url\s*=\s*([^'">\s]+)[^>]*http-equiv\s*=\s*['"]?refresh['"]?""",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            raw = html.unescape(match.group(1)).strip().strip("'\"")
            if raw and not raw.lower().startswith(("javascript:", "about:", "data:", "#")):
                return normalize_redirect_url(base_url, raw)
    return ""


def expected_content(body, domain):
    body = body.lower()
    marker = b"baidu" if domain == "baidu.com" else b"qq.com"
    return (len(body) >= 128 and b"<html" in body and marker in body and
            b"authserver/login" not in body and b"eportal/redirect" not in body)


@dataclass
class Probe:
    online: bool
    captive: bool = False
    detail: str = ""
    checks: tuple = ()


def probe():
    # Ignore system/environment proxies: a proxy's availability is not campus status.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    captive = False
    checks=[]
    for url, domain in PROBES:
        started=time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                                       "Cache-Control": "no-cache"})
            with opener.open(req, timeout=4) as response:
                host = (urlparse(response.url).hostname or "").lower()
                captive |= host in AUTH_HOSTS
                checks.append(f'{domain} HTTP {response.status}，落地域名 {host}，耗时 {time.monotonic()-started:.2f}s')
                if not host_matches(host, domain):
                    continue
                if "generate_204" in url:
                    if response.status == 204:
                        return Probe(True, detail="直连外网正常",checks=tuple(checks))
                elif response.status == 200:
                    body = response.read(16000).lower()
                    if expected_content(body, domain):
                        return Probe(True, detail="外网站点返回正常网页内容",checks=tuple(checks))
        except Exception as exc:
            import re
            codes=','.join(sorted(set(re.findall(r'ERR_[A-Z0-9_]+|WinError \d+',str(exc)))))
            checks.append(f'{domain} {type(exc).__name__} {codes}，耗时 {time.monotonic()-started:.2f}s')
    return Probe(False, captive, "外网探测失败，需核实认证状态",tuple(checks))


@dataclass
class PortalProbe:
    reachable: bool = False
    rate_limited: bool = False
    checks: tuple[str, ...] = ()
    official_entry: bool = False
    unknown_redirect: bool = False
    portal_app: bool = False
    portal_entry: bool = False
    resolved_url: str = ""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def connection_error(exc):
    reason = exc.reason if isinstance(exc, URLError) else exc
    code = getattr(reason, 'winerror', None) or getattr(reason, 'errno', None)
    return type(reason).__name__ + (f' ({code})' if isinstance(code, int) else '')


def report_dns(host, port, step):
    started=time.monotonic()
    try:
        addresses=sorted({row[4][0] for row in socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)})[:8]
        step('DNS',host=host,addresses=addresses,duration_ms=round((time.monotonic()-started)*1000))
        return f'DNS {host} → {", ".join(addresses)}'
    except OSError as exc:
        error=connection_error(exc)
        step('DNS',host=host,error=error,duration_ms=round((time.monotonic()-started)*1000))
        return f'DNS {host}：{error}'


class ObservedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, *, step, **kwargs):
        super().__init__(host, **kwargs)
        self.step=step

    def connect(self):
        # The diagnostic opener is explicitly direct. Keep the standard HTTPS context.
        started=time.monotonic()
        try:
            http.client.HTTPConnection.connect(self)
        except OSError as exc:
            stage='连接前 DNS' if isinstance(exc,socket.gaierror) else 'TCP'
            self.step(stage,host=self.host,port=self.port,error=connection_error(exc),
                      duration_ms=round((time.monotonic()-started)*1000))
            raise
        peer=self.sock.getpeername()[0]
        self.step('TCP',host=self.host,port=self.port,peer=peer,duration_ms=round((time.monotonic()-started)*1000))
        started=time.monotonic()
        try:
            self.sock=self._context.wrap_socket(self.sock,server_hostname=self.host)
        except OSError as exc:
            self.step('TLS',host=self.host,peer=peer,error=connection_error(exc),
                      certificate_error=getattr(exc,'verify_code',None),duration_ms=round((time.monotonic()-started)*1000))
            raise
        self.step('TLS',host=self.host,peer=peer,protocol=self.sock.version(),
                  duration_ms=round((time.monotonic()-started)*1000))


class ObservedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, step):
        super().__init__()
        self.step=step

    def https_open(self, request):
        def connect(host, **kwargs):
            return ObservedHTTPSConnection(host, step=self.step, **kwargs)

        return self.do_open(connect, request, context=self._context)


def portal_link_sample(stop, step):
    """Compare the same school endpoint on both TUN paths, without an HTTP request."""
    host=urlparse(OFFICIAL_PORTAL).hostname
    report_dns(host,443,step)
    if stop.is_set():return
    connection=ObservedHTTPSConnection(host,step=step,timeout=2,context=ssl.create_default_context())
    try:
        connection.connect()
    except OSError:
        pass  # The failing phase has already been saved.
    finally:
        connection.close()


def probe_portal(stop, step=None):
    """Read-only entry checks, with no system proxy, cookies or credential submission."""
    from diagnostics import safe_url
    from service_guard import read_request_allowed

    handlers=[urllib.request.ProxyHandler({}), NoRedirect()]
    if step is not None:handlers.append(ObservedHTTPSHandler(step))
    else:step=lambda *args, **kwargs:None
    opener = urllib.request.build_opener(*handlers)
    checks = []
    resolved = set()
    unknown_redirect = False
    for entry in (REDIRECT_ENTRY, PORTAL, OFFICIAL_PORTAL):
        url = entry
        visited = set()
        bounce_used = False
        for _ in range(8):
            if stop.is_set():
                return PortalProbe(checks=tuple(checks))
            if url in visited:
                break
            visited.add(url)
            school = trusted_auth(url)
            host = urlparse(url).hostname
            if school and host not in resolved:
                resolved.add(host)
                checks.append(report_dns(host,443,step))
            if stop.is_set():
                return PortalProbe(checks=tuple(checks))
            started = time.monotonic()
            body = b''
            try:
                request = urllib.request.Request(url, headers={'User-Agent':'Mozilla/5.0', 'Cache-Control':'no-cache'})
                with opener.open(request, timeout=4) as response:
                    status, location = response.status, response.headers.get('Location')
                    if status == 200 and not school and (url == REDIRECT_ENTRY or school_bounce_target(url)):
                        body = response.read(16384)
            except HTTPError as exc:
                status, location = exc.code, exc.headers.get('Location')
                if status == 200 and not school and (url == REDIRECT_ENTRY or school_bounce_target(url)):
                    try:
                        body = exc.read(16384)
                    except Exception:
                        body = b''
                exc.close()
            except (OSError, ValueError, http.client.HTTPException) as exc:
                checks.append(f'{safe_url(url)}：{connection_error(exc)}，耗时 {time.monotonic()-started:.2f}s')
                step('HTTP 尝试结束',url=safe_url(url),error=connection_error(exc),duration_ms=round((time.monotonic()-started)*1000))
                break
            checks.append(f'{safe_url(url)}：HTTP {status}，耗时 {time.monotonic()-started:.2f}s')
            step('HTTP',url=safe_url(url),status=status,duration_ms=round((time.monotonic()-started)*1000))
            if school and status in (429, 423):
                return PortalProbe(rate_limited=True, checks=tuple(checks))
            if school and status == 200:
                return PortalProbe(reachable=True, checks=tuple(checks),
                                   official_entry=entry==OFFICIAL_PORTAL, unknown_redirect=unknown_redirect,
                                   portal_entry=entry==PORTAL, resolved_url=url)
            target = ''
            redirect_kind = '重定向'
            if status in (301, 302, 303, 307, 308) and location:
                target = normalize_redirect_url(url, location)
            elif status == 200 and not school and (url == REDIRECT_ENTRY or school_bounce_target(url)):
                target = extract_client_redirect(body, url)
                redirect_kind = '页面跳转'
                if not target:
                    break
            else:
                break
            if target:
                checks.append(f'入口{redirect_kind} → {safe_url(target)}')
                http_school = school_http_upgrade(target) and read_request_allowed('GET', 'https://' + target[len('http://'):])
                allowed_bounce = school and not bounce_used and school_bounce_target(target)
                allowed = read_request_allowed('GET', target) or http_school or allowed_bounce
                if allowed_bounce:
                    bounce_used = True
            else:
                allowed = False
            step('重定向',url=safe_url(url),destination=safe_url(target) if target else '无效地址',followed=allowed)
            if not allowed:
                if school or school_bounce_target(url):
                    unknown_redirect = True
                    checks.append('学校入口返回未识别跳转；改查官方 HTTPS 入口')
                break
            url = target
    return PortalProbe(checks=tuple(checks), unknown_redirect=unknown_redirect)


def has_wired_link():
    from network_status import interface_counters
    try:
        return any(row['type']==6 for row in interface_counters())
    except OSError:
        return False


def current_ssid():
    try:
        from network_status import wlan_snapshot
        state=wlan_snapshot()
        if not state.get('error'):return state['ssid']
    except Exception:pass
    import re
    try:
        r = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True,
                           text=True, encoding=locale.getpreferredencoding(False), errors="replace",
                           creationflags=0x08000000, timeout=6)
        match = re.search(r"^\s*SSID\s*:\s*(.+?)\s*$", r.stdout, re.M)
        return match.group(1).strip() if match else ""
    except Exception:
        return ""


async def reconnect_saved_wifi(wifi_list, stop, log):
    # Only called if no SSID is connected; use existing Windows profiles only.
    for item in wifi_list:
        if stop.is_set():
            return False
        ssid = item.get("ssid", "").strip()
        if not ssid:
            continue
        log("WiFi 未连接，尝试恢复已保存的网络")
        def connect():
            return subprocess.run(["netsh", "wlan", "connect", f"name={ssid}"],
                                  capture_output=True, creationflags=0x08000000, timeout=6).returncode
        try:
            await asyncio.to_thread(connect)
            for _ in range(12):
                if stop.is_set():
                    return False
                if await asyncio.to_thread(current_ssid)==ssid:
                    return True
                await asyncio.sleep(1)
        except Exception:
            pass
    return False
