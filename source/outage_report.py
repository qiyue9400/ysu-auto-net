"""Durable, local network observations associated with a confirmed outage."""
import base64
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import threading

from safety import VERSION


REPORT_DIRECTORY = 'outage_reports'
WINDOWS_SNAPSHOT = r'''
$ErrorActionPreference = 'Stop'
$WarningPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$now = Get-Date
$report = @{sampled_at=$now.ToString('o'); errors=@(); windows_events=@()}
try {
    $report.interfaces = @(Get-NetIPConfiguration -All | Where-Object {
        $_.NetAdapter.Status -eq 'Up' -or $_.IPv4DefaultGateway -or $_.IPv6DefaultGateway
    } | Select-Object -First 10 | ForEach-Object {
        @{index=$_.InterfaceIndex; adapter=$_.InterfaceAlias; status=[string]$_.NetAdapter.Status; physical=[bool]$_.NetAdapter.HardwareInterface;
          ipv4=@($_.IPv4Address.IPAddress); ipv6=@($_.IPv6Address.IPAddress);
          dns=@($_.DnsServer.ServerAddresses); gateways=@($_.IPv4DefaultGateway.NextHop)+@($_.IPv6DefaultGateway.NextHop)}
    })
} catch { $report.errors += 'IP 配置: '+$_.Exception.GetType().Name }
try {
    # Windows can select a route from its table without contacting the destination.
    $report.internet_route = @(Find-NetRoute -RemoteIPAddress '1.1.1.1' | Where-Object DestinationPrefix |
        Select-Object InterfaceIndex,InterfaceAlias,DestinationPrefix,NextHop,RouteMetric)
} catch { $report.errors += 'IPv4 路由查找: '+$_.Exception.GetType().Name }
try {
    $gateways = @($report.interfaces | Where-Object { $_.status -eq 'Up' } | ForEach-Object {
        $interface = $_
        $_.gateways | Where-Object { $_ -and $_ -match '^\d{1,3}(\.\d{1,3}){3}$' } | ForEach-Object {
            @{index=$interface.index;address=$_;physical=$interface.physical}
        }
    } | Select-Object -First 3)
    foreach ($item in $gateways) {
        $item.neighbor = @(Get-NetNeighbor -InterfaceIndex $item.index -IPAddress $item.address -ErrorAction SilentlyContinue |
            ForEach-Object { [string]$_.State })
    }
    $physicalGateway = $gateways | Where-Object { $_.physical } | Select-Object -First 1
    if ($physicalGateway) {
        $ping = [System.Net.NetworkInformation.Ping]::new()
        try { $physicalGateway.icmp = [string]$ping.Send($physicalGateway.address,700).Status }
        catch { $physicalGateway.icmp = $_.Exception.GetType().Name }
        finally { $ping.Dispose() }
    }
    $report.gateways = $gateways
} catch { $report.errors += '网关邻居状态: '+$_.Exception.GetType().Name }

function Add-Events($channel, $ids) {
    try {
        $events = @(Get-WinEvent -FilterHashtable @{LogName=$channel; StartTime=$now.AddMinutes(-4); EndTime=$now; Id=$ids} -MaxEvents 48)
        foreach ($entry in $events | Sort-Object TimeCreated) {
            if ($channel -eq 'System' -and $entry.ProviderName -notmatch '^(Netwtw.*|rtwl.*|rtux.*|mtkwl.*|amdkmdag|Microsoft-Windows-NDIS|Microsoft-Windows-Kernel-Power|Microsoft-Windows-Kernel-PnP|User32|EventLog)$') { continue }
            $event = @{channel=$channel; id=$entry.Id; record_id=$entry.RecordId; provider=$entry.ProviderName; time=$entry.TimeCreated.ToString('o')}
            if ($channel -ne 'System') {
                $xml = [xml]$entry.ToXml()
                foreach ($field in $xml.Event.EventData.Data) {
                    if ($field.Name -eq 'SSID') { $event.ssid = [string]$field.'#text' }
                    if ($field.Name -eq 'ReasonCode') { $event.reason_code = [string]$field.'#text' }
                    if ($field.Name -eq 'Reason') {
                        $reason = [string]$field.'#text'
                        if ($reason -match '驱动程序断开|disconnected by the driver') { $event.reason = '驱动程序断开连接' }
                        elseif ($reason -match '建立新连接|establish a new connection') { $event.reason = '建立新连接前断开' }
                    }
                }
            }
            $report.windows_events += $event
        }
    } catch {
        if ($_.FullyQualifiedErrorId -notmatch '^NoMatchingEventsFound') { $report.errors += $channel+': '+$_.Exception.GetType().Name }
    }
}
Add-Events 'Microsoft-Windows-WLAN-AutoConfig/Operational' @(8000,8001,8002,8003,11000,11001,11002,11005,11006,11010)
Add-Events 'System' @(41,1074,5001,5002,5005,5006,6005,6006,6008,6062,7021,8000,10400,10401,10402)
$report | ConvertTo-Json -Depth 6 -Compress
'''


def collect_windows():
    command = Path(os.environ.get('SystemRoot', r'C:\Windows'))/'System32'/'WindowsPowerShell'/'v1.0'/'powershell.exe'
    encoded = base64.b64encode(WINDOWS_SNAPSHOT.encode('utf-16-le')).decode('ascii')
    try:
        result = subprocess.run([str(command),'-NoLogo','-NoProfile','-NonInteractive','-EncodedCommand',encoded],
                                capture_output=True, timeout=14, creationflags=0x08000000, check=True)
        snapshot = json.loads(result.stdout.decode('utf-8-sig'))
        return snapshot if isinstance(snapshot,dict) else {'errors':['Windows 返回无效格式']}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'errors':['Windows 采样未完成: '+type(exc).__name__]}


def report_path(root, account, start):
    when = datetime.fromtimestamp(start)
    key = when.strftime('%Y%m%d-%H%M%S-%f')+'-'+account[:16]
    return Path(root)/REPORT_DIRECTORY/when.strftime('%Y-%m-%d')/key/'diagnosis.jsonl'


class OutageReport:
    def __init__(self, root, account, start, logger):
        self.path = report_path(root, account, start)
        self.start = start
        self.logger = logger
        self.lock = threading.Lock()
        self.windows_lock = threading.Lock()
        self.seen_windows = set()
        self.compared_networks = set()

    def record(self, event, **fields):
        try:
            row = dict(version=VERSION, outage_start=self.start, time=datetime.now().astimezone().isoformat(), event=event, **fields)
            raw = (json.dumps(row,ensure_ascii=False)+'\n').encode('utf-8')
            with self.lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open('a+b', buffering=0) as out:
                    if out.seek(0,os.SEEK_END):
                        out.seek(-1,os.SEEK_END)
                        if out.read(1)!=b'\n':out.write(b'\n')
                    out.write(raw)
                    os.fsync(out.fileno())
        except (OSError,ValueError,TypeError) as exc:
            self.logger.warning('断联诊断写入失败：%s',type(exc).__name__)

    def snapshot(self, phase, wlan=None, **fields):
        # Record the WLAN state at the trigger, before an asynchronous Windows query.
        if wlan is None:
            try:
                from network_status import wlan_snapshot
                wlan=wlan_snapshot()
            except (OSError,ValueError) as exc:
                wlan={'error':type(exc).__name__}
        keys=('ssid','profile','interface_count','signal','channel','rx_link','tx_link','error')
        self.record('连接快照',phase=phase,wifi={key:wlan.get(key) for key in keys},**fields)
        triggered=datetime.now().astimezone().isoformat()
        try:
            threading.Thread(target=self._windows,args=(phase,triggered),daemon=True,name='outage-windows-snapshot').start()
        except RuntimeError as exc:
            self.record('Windows 采样未启动',phase=phase,error=type(exc).__name__)

    def _windows(self, phase, triggered):
        with self.windows_lock:
            result=collect_windows()
            fresh=[]
            for event in result.pop('windows_events',[]):
                key=(event['channel'],event['record_id'])
                if key not in self.seen_windows:
                    self.seen_windows.add(key)
                    fresh.append(event)
            self.record('Windows 网络与事件',phase=phase,triggered_at=triggered,windows_events=fresh,**result)


def report_text(path):
    lines=['断联诊断报告 · 只读采样；以各项观测时间为准。','']
    with Path(path).open(encoding='utf-8',errors='replace') as stream:
        for line in stream:
            try:
                row=json.loads(line)
                time,event=row.pop('time'),row.pop('event')
            except (ValueError,KeyError,AttributeError,TypeError):
                lines.extend(('一行未完整保存，继续读取后面的记录。',''))
                continue
            row.pop('version',None)
            row.pop('outage_start',None)
            lines.extend((f'{time}  {event}',json.dumps(row,ensure_ascii=False,indent=2),''))
    return '\n'.join(lines)
