"""Local Windows WLAN/IP Helper telemetry. Never reads WiFi keys or calls an ISP service."""
from __future__ import annotations
import ctypes as c
from ctypes import wintypes as w
import threading
import time

SERVICES=('中国电信','校园网','中国移动','中国联通')

class GUID(c.Structure):
    _fields_=[('a',w.DWORD),('b',w.WORD),('d',w.WORD),('e',w.BYTE*8)]
    def key(self):return bytes(self).hex()
class SSID(c.Structure):
    _fields_=[('length',w.DWORD),('value',w.BYTE*32)]
    def text(self):
        raw=bytes(self.value)[:min(self.length,32)]
        try:return raw.decode('utf-8')
        except UnicodeDecodeError:return raw.decode('gb18030',errors='replace')
class Interface(c.Structure):
    _fields_=[('guid',GUID),('description',w.WCHAR*256),('state',w.DWORD)]
class Profile(c.Structure):
    _fields_=[('name',w.WCHAR*256),('flags',w.DWORD)]
class Available(c.Structure):
    _fields_=[('profile',w.WCHAR*256),('ssid',SSID),('bss_type',w.DWORD),
        ('bssids',w.DWORD),('connectable',w.BOOL),('reason',w.DWORD),
        ('phy_count',w.DWORD),('phys',w.DWORD*8),('more_phys',w.BOOL),
        ('signal',w.DWORD),('security',w.BOOL),('auth',w.DWORD),
        ('cipher',w.DWORD),('flags',w.DWORD),('reserved',w.DWORD)]
class Association(c.Structure):
    _fields_=[('ssid',SSID),('bss_type',w.DWORD),('bssid',w.BYTE*6),
        ('phy_type',w.DWORD),('phy_index',w.DWORD),('signal',w.DWORD),('rx',w.DWORD),('tx',w.DWORD)]
class Security(c.Structure):
    _fields_=[('enabled',w.BOOL),('one_x',w.BOOL),('auth',w.DWORD),('cipher',w.DWORD)]
class Connection(c.Structure):
    _fields_=[('state',w.DWORD),('mode',w.DWORD),('profile',w.WCHAR*256),('association',Association),('security',Security)]
class ConnectParams(c.Structure):
    _fields_=[('mode',w.DWORD),('profile',w.LPCWSTR),('ssid',c.c_void_p),('bssids',c.c_void_p),('bss_type',w.DWORD),('flags',w.DWORD)]
class IfRow(c.Structure):
    _fields_=[('luid',c.c_uint64),('index',w.DWORD),('guid',GUID),('alias',w.WCHAR*257),
        ('description',w.WCHAR*257),('address_length',w.DWORD),('address',w.BYTE*32),('permanent_address',w.BYTE*32),
        *[(n,w.DWORD) for n in ('mtu','type','tunnel','media','physical_media','access','direction')],
        ('flags',w.BYTE),*[(n,w.DWORD) for n in ('oper_status','admin_status','media_state')],
        ('network_guid',GUID),('connection_type',w.DWORD),
        *[(n,c.c_uint64) for n in ('tx_link','rx_link','rx_bytes','in_unicast','in_non_unicast',
        'in_discards','in_errors','in_unknown','in_unicast_bytes','in_multicast_bytes','in_broadcast_bytes',
        'tx_bytes','out_unicast','out_non_unicast','out_discards','out_errors',
        'out_unicast_bytes','out_multicast_bytes','out_broadcast_bytes','out_queue')]]
class IfTable(c.Structure):
    _fields_=[('count',w.DWORD),('rows',IfRow*1)]

def _rows(ptr,typ):
    count=c.cast(ptr,c.POINTER(w.DWORD))[0]
    if count>4096:raise ValueError('Invalid Windows table length')
    return [typ.from_buffer_copy(c.string_at(ptr.value+8+i*c.sizeof(typ),c.sizeof(typ))) for i in range(count)]

def wlan_snapshot(inventory=False,scan=False):
    """Read the Windows cache. No active scan or profile key export."""
    api=c.WinDLL('wlanapi')
    api.WlanOpenHandle.argtypes=(w.DWORD,c.c_void_p,c.POINTER(w.DWORD),c.POINTER(w.HANDLE))
    api.WlanCloseHandle.argtypes=(w.HANDLE,c.c_void_p)
    api.WlanEnumInterfaces.argtypes=(w.HANDLE,c.c_void_p,c.POINTER(c.c_void_p))
    api.WlanQueryInterface.argtypes=(w.HANDLE,c.POINTER(GUID),w.DWORD,c.c_void_p,c.POINTER(w.DWORD),c.POINTER(c.c_void_p),c.POINTER(w.DWORD))
    api.WlanGetProfileList.argtypes=(w.HANDLE,c.POINTER(GUID),c.c_void_p,c.POINTER(c.c_void_p))
    api.WlanGetAvailableNetworkList.argtypes=(w.HANDLE,c.POINTER(GUID),w.DWORD,c.c_void_p,c.POINTER(c.c_void_p))
    api.WlanFreeMemory.argtypes=(c.c_void_p,)
    api.WlanScan.argtypes=(w.HANDLE,c.POINTER(GUID),c.c_void_p,c.c_void_p,c.c_void_p)
    handle=w.HANDLE();version=w.DWORD();buffers=[]
    result=dict(ssid='',profile='',interface='',interface_count=None,signal=None,channel=None,rx_link=0,tx_link=0,networks=[],error='')
    try:
        code=api.WlanOpenHandle(2,None,c.byref(version),c.byref(handle))
        if code:raise OSError(code,'WlanOpenHandle')
        ptr=c.c_void_p()
        code=api.WlanEnumInterfaces(handle,None,c.byref(ptr))
        if code:raise OSError(code,'WlanEnumInterfaces')
        buffers.append(ptr)
        interfaces=_rows(ptr,Interface)
        result['interface_count']=len(interfaces)
        for interface in interfaces:
            guid=c.byref(interface.guid);key=interface.guid.key()
            if scan:api.WlanScan(handle,guid,None,None,None)
            size=w.DWORD();typ=w.DWORD();connection=c.c_void_p()
            code=api.WlanQueryInterface(handle,guid,7,None,c.byref(size),c.byref(connection),c.byref(typ))
            if connection:buffers.append(connection)
            if code==0 and size.value>=c.sizeof(Connection):
                current=c.cast(connection,c.POINTER(Connection)).contents
                if current.state==1 and not result['ssid']:
                    assoc=current.association
                    result.update(ssid=assoc.ssid.text(),profile=current.profile,interface=key,
                        signal=int(assoc.signal),rx_link=assoc.rx*1000,tx_link=assoc.tx*1000)
                    channel=c.c_void_p()
                    if api.WlanQueryInterface(handle,guid,8,None,c.byref(size),c.byref(channel),c.byref(typ))==0:
                        buffers.append(channel)
                        if size.value>=4:result['channel']=c.cast(channel,c.POINTER(w.DWORD))[0]
            if not inventory:continue
            available=c.c_void_p();networks=[]
            if api.WlanGetAvailableNetworkList(handle,guid,2,None,c.byref(available))==0:
                buffers.append(available);networks=_rows(available,Available)
            profiles=c.c_void_p();saved=[]
            if api.WlanGetProfileList(handle,guid,None,c.byref(profiles))==0:
                buffers.append(profiles);saved=[p.name for p in _rows(profiles,Profile)]
            for name in saved:
                matches=[n for n in networks if n.profile==name]
                best=max(matches,key=lambda n:n.signal) if matches else None
                result['networks'].append(dict(ssid=best.ssid.text() if best else name,
                    profile=name,interface=key,saved=True,available=bool(best and best.connectable),
                    signal=int(best.signal) if best else None))
            for n in networks:
                if n.profile in saved:continue
                result['networks'].append(dict(ssid=n.ssid.text(),profile='',interface=key,
                    saved=False,available=bool(n.connectable),signal=int(n.signal)))
    except (OSError,ValueError) as exc:
        result['error']=f'无线状态读取受限（{getattr(exc,"winerror",None) or getattr(exc,"errno",None) or type(exc).__name__}）'
    finally:
        for ptr in buffers:api.WlanFreeMemory(ptr)
        if handle:api.WlanCloseHandle(handle,None)
    return result

def interface_counters():
    api=c.WinDLL('iphlpapi');ptr=c.c_void_p()
    api.GetIfTable2.argtypes=(c.POINTER(c.c_void_p),);api.GetIfTable2.restype=w.DWORD
    api.FreeMibTable.argtypes=(c.c_void_p,)
    code=api.GetIfTable2(c.byref(ptr))
    if code:raise OSError(code,'GetIfTable2')
    try:
        count=c.cast(ptr,c.POINTER(w.DWORD))[0]
        if count>4096:raise ValueError('Invalid IP Helper table')
        rows=[]
        for i in range(count):
            row=IfRow.from_buffer_copy(c.string_at(ptr.value+IfTable.rows.offset+i*c.sizeof(IfRow),c.sizeof(IfRow)))
            if row.oper_status==1 and row.type in (6,71) and row.flags&1 and row.tunnel==0:
                rows.append(dict(interface=row.guid.key(),alias=row.alias,type=row.type,
                    rx_bytes=int(row.rx_bytes),tx_bytes=int(row.tx_bytes),rx_link=int(row.rx_link),tx_link=int(row.tx_link)))
        return rows
    finally:api.FreeMibTable(ptr)

def connect_profile(target):
    """Request only; the caller must verify the resulting SSID and profile."""
    api=c.WinDLL('wlanapi');handle=w.HANDLE();version=w.DWORD()
    api.WlanOpenHandle.argtypes=(w.DWORD,c.c_void_p,c.POINTER(w.DWORD),c.POINTER(w.HANDLE))
    api.WlanConnect.argtypes=(w.HANDLE,c.POINTER(GUID),c.POINTER(ConnectParams),c.c_void_p)
    api.WlanCloseHandle.argtypes=(w.HANDLE,c.c_void_p)
    raw=bytes.fromhex(target['interface'])
    if len(raw)!=16 or not target.get('profile') or not target.get('saved'):raise ValueError('Saved Windows profile required')
    guid=GUID.from_buffer_copy(raw);params=ConnectParams(0,target['profile'],None,None,1,0)
    try:
        code=api.WlanOpenHandle(2,None,c.byref(version),c.byref(handle))
        if code:raise OSError(code,'WlanOpenHandle')
        code=api.WlanConnect(handle,c.byref(guid),c.byref(params),None)
        if code:raise OSError(code,'WlanConnect')
        return True
    finally:
        if handle:api.WlanCloseHandle(handle,None)

def normalize_priorities(items):
    out=[];seen=set()
    for item in items:
        ssid=str(item.get('ssid','')).strip();profile=str(item.get('profile') or ssid)
        if ssid and (ssid,profile) not in seen:
            out.append(dict(ssid=ssid,profile=profile));seen.add((ssid,profile))
    return out[:32]

def choose_wifi(cfg,snapshot,blocked=(),*,fallback=False):
    priorities=normalize_priorities(cfg.get('wifi_list',[]));current=snapshot.get('ssid','')
    if not priorities or snapshot.get('error'):return None
    current_rank=next((i for i,p in enumerate(priorities) if p['ssid']==current),len(priorities))
    if current and not cfg.get('prefer_wifi',True):return None
    for i,item in enumerate(priorities):
        # An unlisted working hotspot is kept unless the explicit FIRST choice appears.
        if fallback:
            if current_rank==len(priorities) or i<=current_rank:continue
        elif current and (i>=current_rank or (current_rank==len(priorities) and i>0)):break
        for network in snapshot.get('networks',[]):
            if (network['interface'],network['profile']) in blocked:continue
            if (network['saved'] and network['available'] and network['ssid']==item['ssid'] and
                    network['profile']==item['profile'] and network['ssid']!=current):return network
    return None

class RateSampler:
    def __init__(self):self.previous=None
    def sample(self,row,now):
        previous=self.previous;self.previous=(dict(row),now) if row else None
        if not row or not previous:return None,None
        old,at=previous;elapsed=now-at
        if row['interface']!=old['interface'] or elapsed<=0 or elapsed>30:return None,None
        down=row['rx_bytes']-old['rx_bytes'];up=row['tx_bytes']-old['tx_bytes']
        if min(down,up)<0:return None,None
        return down/elapsed,up/elapsed

def format_rate(value):
    if value is None:return '采样中'
    if value>=1024**2:return f'{value/1024**2:.2f} MB/s'
    if value>=1024:return f'{value/1024:.1f} KB/s'
    return f'{max(0,value):.0f} B/s'

class Telemetry:
    def __init__(self,publish):
        self.publish=publish;self.stop=threading.Event();self.refresh=threading.Event()
        self.lock=threading.Lock();self.snapshot={}
        self.thread=threading.Thread(target=self.run,name='network-status',daemon=True)
    def start(self):self.thread.start()
    def read(self):
        with self.lock:return dict(self.snapshot)
    def request_refresh(self):self.refresh.set()
    def run(self):
        sampler=RateSampler();inventory=[];next_inventory=0;next_scan=0;last_error=None
        while not self.stop.is_set():
            now=time.monotonic()
            try:
                manual=self.refresh.is_set();refresh=manual or now>=next_inventory
                scan=manual or now>=next_scan
                self.refresh.clear();state=wlan_snapshot(refresh,scan)
                if scan:next_scan=now+60
                if refresh:inventory=state['networks'];next_inventory=now+15
                state['networks']=inventory;rows=interface_counters()
                row=next((r for r in rows if r['interface']==state['interface']),None)
                if row is None:row=next((r for r in rows if r['type']==6),None)
                state['adapter']=row['alias'] if row else ''
                state['down'],state['up']=sampler.sample(row,now)
                state['observed_at']=time.time()
                with self.lock:self.snapshot=state
                self.publish(state);last_error=None
            except Exception as exc:
                # Display telemetry errors cannot stop authentication.
                name=type(exc).__name__
                if name!=last_error:self.publish(dict(error='连接信息暂不可读取（'+name+'）',networks=[]));last_error=name
            self.stop.wait(2)
