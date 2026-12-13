import io
import json
import logging
from pathlib import Path
import ssl
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from media import incident_files
from network import OFFICIAL_PORTAL, PORTAL, PORTAL_APP, REDIRECT_ENTRY, ObservedHTTPSConnection, probe_portal
from outage_report import OutageReport, report_text
from safety import Ledger


class OutageReportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)
        self.ledger=Ledger(self.folder/'safety.db','fixture')
        self.ledger.confirm_connection(False)
        self.outage=self.ledger.outage_timeline()[0]
        self.report=OutageReport(self.folder,self.ledger.account,self.outage['start'],logging.getLogger('test'))

    def test_report_is_visible_for_outage_without_login_and_can_resume_after_partial_row(self):
        self.report.record('确认断联')
        with self.report.path.open('ab') as out:
            out.write(b'{"incomplete":')
        resumed=OutageReport(self.folder,self.ledger.account,self.outage['start'],logging.getLogger('test'))
        resumed.record('外网恢复')
        text=report_text(resumed.path)
        self.assertIn('确认断联',text)
        self.assertIn('一行未完整保存',text)
        self.assertIn('外网恢复',text)
        rows=incident_files(self.folder,self.ledger,self.outage)
        self.assertEqual([(row['type'],row['path']) for row in rows],[('断联诊断',resumed.path)])
        self.assertEqual(self.ledger.status()['used'],0)

    def test_windows_events_are_deduplicated_but_samples_keep_both_times(self):
        event={'channel':'System','record_id':42,'id':5001}
        with patch('outage_report.collect_windows',side_effect=[
                {'sampled_at':'a','windows_events':[event]}, {'sampled_at':'b','windows_events':[event]}]):
            self.report._windows('切换 WiFi 前','at1')
            self.report._windows('切换 WiFi 后','at2')
        before,after=map(json.loads,self.report.path.read_text('utf-8').splitlines())
        self.assertEqual(before['windows_events'],[event])
        self.assertEqual(after['windows_events'],[])
        self.assertEqual((after['triggered_at'],after['sampled_at']),('at2','b'))


class PortalDiagnosticsTests(unittest.TestCase):
    def test_captive_http_200_script_redirect_upgrades_to_https_school_portal(self):
        requests=[]
        ac_http='http://auth1.ysu.edu.cn/portal/portal-main?sessionId=test1'
        ac_https='https://auth1.ysu.edu.cn/portal/portal-main?sessionId=test1'
        def respond(request,timeout):
            url=request.full_url
            requests.append(url)
            if url==REDIRECT_ENTRY:
                body=f"<script>top.self.location.href='{ac_http}'</script>".encode('utf-8')
                raise HTTPError(url,200,'',{},io.BytesIO(body))
            if url==ac_http:
                raise HTTPError(url,308,'',{'Location':ac_https},io.BytesIO())
            if url==ac_https:
                raise HTTPError(url,200,'',{},io.BytesIO(b'<html>portal</html>'))
            raise AssertionError('unexpected '+url)
        opener=Mock()
        opener.open.side_effect=respond
        with patch('network.urllib.request.build_opener',return_value=opener),patch('network.socket.getaddrinfo',return_value=[]):
            result=probe_portal(threading.Event())
        self.assertEqual(requests,[REDIRECT_ENTRY,ac_http,ac_https])
        self.assertTrue(result.reachable)
        self.assertFalse(result.portal_entry or result.official_entry or result.portal_app)
        self.assertEqual(result.resolved_url,ac_https)

    def test_school_redirect_to_124_bounce_recovers_portal_entry(self):
        requests=[]
        bounce='http://124.124.124.124/test'
        ac_https='https://auth1.ysu.edu.cn/portal/portal-main?sessionId=test2'
        def respond(request,timeout):
            url=request.full_url
            requests.append(url)
            if url==REDIRECT_ENTRY:
                raise HTTPError(url,200,'',{},io.BytesIO(b'<html>plain</html>'))
            if url==PORTAL:
                raise HTTPError(url,302,'',{'Location':bounce},io.BytesIO())
            if url==bounce:
                body=f'<script>window.location.replace("{ac_https}")</script>'.encode('utf-8')
                raise HTTPError(url,200,'',{},io.BytesIO(body))
            if url==ac_https:
                raise HTTPError(url,200,'',{},io.BytesIO(b'<html>portal</html>'))
            raise AssertionError('unexpected '+url)
        opener=Mock()
        opener.open.side_effect=respond
        with patch('network.urllib.request.build_opener',return_value=opener),patch('network.socket.getaddrinfo',return_value=[]):
            result=probe_portal(threading.Event())
        self.assertEqual(requests,[REDIRECT_ENTRY,PORTAL,bounce,ac_https])
        self.assertTrue(result.reachable and result.portal_entry)
        self.assertFalse(result.official_entry or result.portal_app)
        self.assertEqual(result.resolved_url,ac_https)

    def test_124_bounce_to_untrusted_host_is_rejected_without_probing_portal_root(self):
        requests=[]
        bounce='http://124.124.124.124/test'
        def respond(request,timeout):
            url=request.full_url
            requests.append(url)
            if url==REDIRECT_ENTRY:
                raise HTTPError(url,200,'',{},io.BytesIO(b'<html>plain</html>'))
            if url==PORTAL:
                raise HTTPError(url,302,'',{'Location':bounce},io.BytesIO())
            if url==OFFICIAL_PORTAL:
                raise HTTPError(url,302,'',{'Location':PORTAL},io.BytesIO())
            if url==bounce:
                raise HTTPError(url,302,'',{'Location':'http://miwifi.com/hijack'},io.BytesIO())
            raise AssertionError('unexpected '+url)
        opener=Mock()
        opener.open.side_effect=respond
        with patch('network.urllib.request.build_opener',return_value=opener),patch('network.socket.getaddrinfo',return_value=[]):
            result=probe_portal(threading.Event())
        self.assertNotIn(PORTAL_APP,requests)
        self.assertFalse(result.reachable)
        self.assertTrue(result.unknown_redirect)

    def test_meta_refresh_redirect_unescapes_query_and_resolves(self):
        from network import extract_client_redirect
        html_body=b'<meta http-equiv="refresh" content="0; url=https://auth1.ysu.edu.cn/portal/portal-main?a=1&amp;b=2">'
        self.assertEqual(extract_client_redirect(html_body,REDIRECT_ENTRY),'https://auth1.ysu.edu.cn/portal/portal-main?a=1&b=2')

    def test_redirect_location_with_unencoded_space_is_percent_encoded(self):
        import http.client
        from network import normalize_redirect_url
        raw='https://auth1.ysu.edu.cn/portal/portal-main?sessionId=s1&accessTime=2026-11-30 08:43:36.123&from=portal'
        encoded='https://auth1.ysu.edu.cn/portal/portal-main?sessionId=s1&accessTime=2026-11-30%2008:43:36.123&from=portal'
        self.assertEqual(normalize_redirect_url(PORTAL,raw),encoded)
        self.assertEqual(normalize_redirect_url(PORTAL,'https://auth1.ysu.edu.cn/bad\r\nX-Test: 1'),'')
        requests=[]
        def respond(request,timeout):
            url=request.full_url
            # Verify http.client path validation accepts the URL we actually send.
            http.client.HTTPConnection('auth1.ysu.edu.cn',443)._validate_path('/' + url.split('auth1.ysu.edu.cn/',1)[1]) if 'auth1.ysu.edu.cn/' in url else None
            requests.append(url)
            if url==REDIRECT_ENTRY:
                raise HTTPError(url,200,'',{},io.BytesIO(b"<script>location.href='https://auth1.ysu.edu.cn/eportal/index.jsp?q=1'</script>"))
            if url=='https://auth1.ysu.edu.cn/eportal/index.jsp?q=1':
                raise HTTPError(url,302,'',{'Location':raw},io.BytesIO())
            if url==encoded:
                raise HTTPError(url,200,'',{},io.BytesIO(b'<html>ok</html>'))
            raise AssertionError('unexpected '+url)
        opener=Mock()
        opener.open.side_effect=respond
        with patch('network.urllib.request.build_opener',return_value=opener),patch('network.socket.getaddrinfo',return_value=[]):
            result=probe_portal(threading.Event())
        self.assertTrue(result.reachable)
        self.assertEqual(result.resolved_url,encoded)
        self.assertEqual(requests,[REDIRECT_ENTRY,'https://auth1.ysu.edu.cn/eportal/index.jsp?q=1',encoded])

    def test_http_exception_on_one_entry_does_not_abort_probe_portal(self):
        import http.client
        opener=Mock()
        opener.open.side_effect=[http.client.InvalidURL('bad'),HTTPError(PORTAL,200,'',{},io.BytesIO())]
        with patch('network.urllib.request.build_opener',return_value=opener),patch('network.socket.getaddrinfo',return_value=[]):
            result=probe_portal(threading.Event())
        self.assertTrue(result.reachable and result.portal_entry)
    def test_tls_certificate_failure_retains_tcp_peer_and_reports_exact_phase(self):
        events=[]
        connection=ObservedHTTPSConnection('auth1.ysu.edu.cn',step=lambda phase,**fields:events.append((phase,fields)))
        peer=Mock()
        peer.getpeername.return_value=('192.0.2.2',443)
        context=Mock()
        error=ssl.SSLCertVerificationError(1,'private data')
        error.verify_code=62
        context.wrap_socket.side_effect=error
        connection._context=context

        def tcp_open(instance):
            instance.sock=peer

        with patch('network.http.client.HTTPConnection.connect',new=tcp_open):
            with self.assertRaises(ssl.SSLCertVerificationError):connection.connect()
        self.assertEqual([phase for phase,_ in events],['TCP','TLS'])
        self.assertEqual(events[0][1]['peer'],'192.0.2.2')
        self.assertEqual(events[1][1]['certificate_error'],62)
        self.assertNotIn('private data',str(events))

    def test_diagnostic_redirect_does_not_log_tokens_or_request_unknown_ip(self):
        opener=Mock()
        opener.open.side_effect=[HTTPError(REDIRECT_ENTRY,200,'',{},io.BytesIO()),
            HTTPError(PORTAL,302,'',{'Location':'http://192.0.2.2/private?ticket=secret'},io.BytesIO()),
            HTTPError(OFFICIAL_PORTAL,200,'',{},io.BytesIO())]
        events=[]
        with patch('network.urllib.request.build_opener',return_value=opener),patch('network.socket.getaddrinfo',return_value=[]):
            result=probe_portal(threading.Event(),lambda phase,**fields:events.append((phase,fields)))
        redirect=next(row for phase,row in events if phase=='重定向')
        self.assertFalse(redirect['followed'])
        self.assertTrue(result.official_entry)
        self.assertNotIn('ticket=secret',str(events))
        addresses=[call.args[0].full_url for call in opener.open.call_args_list]
        self.assertEqual(addresses,[REDIRECT_ENTRY,PORTAL,OFFICIAL_PORTAL])
