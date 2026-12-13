"""Durable local MJPEG recording of our authentication page, maximum 180 s.

RIFF layout: https://learn.microsoft.com/windows/win32/directshow/avi-riff-file-reference
No screen-wide capture, remote services, FFmpeg installation or new codec needed.
"""
import asyncio
from datetime import datetime
import io
import json
import math
import os
from pathlib import Path
import re
import struct
import time
import uuid

from diagnostics import durable_write
from safety import VERSION

WIDTH,HEIGHT,FPS=960,600,2


def chunk(tag,payload):
    return tag+struct.pack('<I',len(payload))+payload+(b'\0' if len(payload)%2 else b'')


class AviWriter:
    """Each committed frame has a flushed header; crash leaves readable frames."""
    def __init__(self,path,width=WIDTH,height=HEIGHT,fps=FPS):
        self.path=Path(path);self.width=width;self.height=height;self.fps=fps
        self.frames=[];self.data_size=0;self.closed=False
        self.file=self.path.open('w+b');self._update_header(False)
        self.movi_type=self.file.tell()-4
        self.data_start=self.file.tell()

    def _header(self,indexed):
        n=len(self.frames);size=self.width*self.height*3
        main=struct.pack('<14I',int(1e6/self.fps),0,0,0x10 if indexed else 0,n,0,1,size,self.width,self.height,0,0,0,0)
        stream=struct.pack('<4s4sIHHIIIIIIIIhhhh',b'vids',b'MJPG',0,0,0,0,1,self.fps,0,n,size,0xffffffff,0,0,0,self.width,self.height)
        fmt=struct.pack('<IiiHH4sIiiII',40,self.width,self.height,1,24,b'MJPG',size,0,0,0,0)
        hdrl=chunk(b'LIST',b'hdrl'+chunk(b'avih',main)+chunk(b'LIST',b'strl'+chunk(b'strh',stream)+chunk(b'strf',fmt)))
        total=12+len(hdrl)+12+self.data_size+(8+16*n if indexed else 0)
        return b'RIFF'+struct.pack('<I',total-8)+b'AVI '+hdrl+b'LIST'+struct.pack('<I',4+self.data_size)+b'movi'

    def _update_header(self,indexed):
        position=self.file.tell();header=self._header(indexed)
        self.file.seek(0);self.file.write(header)
        self.file.seek(max(position,len(header)));self.file.flush();os.fsync(self.file.fileno())

    def append(self,jpeg):
        if self.closed:raise RuntimeError('Recording already finalized')
        position=self.file.tell();self.file.write(chunk(b'00dc',jpeg))
        self.file.flush();os.fsync(self.file.fileno())
        self.frames.append((position-self.movi_type,len(jpeg)))
        self.data_size+=8+len(jpeg)+(len(jpeg)%2)
        self._update_header(False)

    def close(self):
        if self.closed:return
        try:
            index=b''.join(struct.pack('<4sIII',b'00dc',0x10,offset,length) for offset,length in self.frames)
            self.file.write(chunk(b'idx1',index));self._update_header(True)
        finally:self.file.close();self.closed=True


def avi_frames(path):
    """Stream our MJPEG files for the built-in viewer, including no-index files."""
    with Path(path).open('rb') as stream:
        if stream.read(4)!=b'RIFF':return
        stream.seek(12)
        while True:
            header=stream.read(8)
            if len(header)<8:return
            tag,size=struct.unpack('<4sI',header)
            if tag==b'LIST':
                kind=stream.read(4)
                if kind==b'movi':break
                stream.seek(size-4+(size%2),1)
            else:stream.seek(size+(size%2),1)
        while True:
            header=stream.read(8)
            if len(header)<8:return
            tag,size=struct.unpack('<4sI',header)
            if tag not in (b'00dc',b'00db') or size>8_000_000:return
            raw=stream.read(size)
            if len(raw)!=size:return
            if size%2:stream.read(1)
            yield raw


async def minimize_page(page):
    if page is None or page.is_closed():return
    session=None
    try:
        session=await page.context.new_cdp_session(page)
        window=await session.send('Browser.getWindowForTarget')
        await session.send('Browser.setWindowBounds',dict(windowId=window['windowId'],bounds=dict(windowState='minimized')))
    except Exception:pass
    finally:
        if session:
            try:await session.detach()
            except Exception:pass


async def masked_page(page,cfg):
    # Kept as one capture boundary; the user requests no extra masking.
    return await page.screenshot(type='png',timeout=700,animations='disabled')


class Recording:
    def __init__(self,root,account,outage_start,cfg,log,on_end=None,limit=180,clock=time.monotonic):
        self.root=Path(root);self.cfg=cfg;self.log=log;self.on_end=on_end
        self.clock=clock;self.limit=min(180,max(.1,limit));self.started=self.clock()
        now=datetime.now();ident=now.strftime('%Y%m%d-%H%M%S-%f')+'-'+uuid.uuid4().hex[:6]
        self.folder=self.root/'recordings'/now.strftime('%Y-%m-%d')/ident
        self.folder.mkdir(parents=True,exist_ok=False)
        self.record=dict(version=VERSION,id=ident,account=account,outage_start=outage_start,
            started_at=now.timestamp(),ended_at=None,reason='',active=True,attempt_ids=[],frames=0,
            duration=0,limit_seconds=180,video='reconnect.avi',fps=FPS,privacy='按用户要求原样保存认证页面，无额外遮挡；不录音')
        self.active=True;self.page=None;self.stage='开始自动重连，准备打开认证浏览器'
        self.writer=AviWriter(self.folder/'reconnect.avi');self.last_jpeg=None;self.task=None
        self._save()

    @staticmethod
    def already_recorded(root,account,outage_start):
        for path in (Path(root)/'recordings').glob('*/*/record.json'):
            try:
                row=json.loads(path.read_text('utf-8'))
                if row.get('account')==account and row.get('outage_start')==outage_start:return True
            except (OSError,ValueError):continue
        return False

    def _save(self):
        durable_write(self.folder/'record.json',json.dumps(self.record,ensure_ascii=False,indent=2).encode('utf-8'))

    def add_attempt(self,ident):
        if ident not in self.record['attempt_ids']:
            self.record['attempt_ids'].append(ident);self._save()

    def start(self):
        self.loop=asyncio.get_running_loop()
        self.task=asyncio.create_task(self._loop())

    def request_finish(self,reason):
        if self.active and hasattr(self,'loop') and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(lambda:asyncio.create_task(self.finish(reason)))

    async def attach(self,page):
        self.page=page
        if self.active:
            try:await page.bring_to_front()
            except Exception:pass

    async def detach(self,page):
        if self.page==page:self.page=None

    def _status_image(self):
        from PIL import Image,ImageDraw,ImageFont
        image=Image.new('RGB',(WIDTH,HEIGHT),'#F3F6FB');draw=ImageDraw.Draw(image)
        try:font=ImageFont.truetype('msyh.ttc',22)
        except OSError:font=ImageFont.load_default()
        draw.text((42,60),f'校园网自动重连 v{VERSION} · 过程记录',fill='#18243B',font=font)
        draw.text((42,130),self.stage[:38],fill='#3867F4',font=font)
        draw.text((42,210),datetime.now().strftime('%Y-%m-%d %H:%M:%S'),fill='#64748B',font=font)
        draw.text((42,280),'等待、页面未就绪或截图不可用时显示此状态。',fill='#64748B',font=font)
        return image

    async def capture(self):
        from PIL import Image
        image=None
        if self.page and not self.page.is_closed():
            try:
                remaining=self.limit-(self.clock()-self.started)
                if remaining>.05:
                    raw=await asyncio.wait_for(masked_page(self.page,self.cfg),timeout=min(.9,remaining))
                    image=Image.open(io.BytesIO(raw)).convert('RGB').resize((WIDTH,HEIGHT))
            except (Exception,asyncio.TimeoutError):pass
        if image is None:image=self._status_image()
        buf=io.BytesIO();image.save(buf,format='JPEG',quality=70);self.last_jpeg=buf.getvalue()
        elapsed=min(self.limit,max(0,self.clock()-self.started))
        required=min(math.ceil(self.limit*FPS),max(1,math.ceil(elapsed*FPS)))
        while len(self.writer.frames)<required:self.writer.append(self.last_jpeg)
        self.record['frames']=len(self.writer.frames);self.record['duration']=len(self.writer.frames)/FPS
        self._save()

    async def _loop(self):
        try:
            while self.active:
                if self.clock()-self.started>=self.limit:
                    await self.finish('达到3分钟上限，未恢复也停止录制');return
                await self.capture()
                await asyncio.sleep(min(.5,max(0,self.limit-(self.clock()-self.started))))
        except asyncio.CancelledError:raise
        except Exception as exc:
            self.record['capture_error']=type(exc).__name__
            await self.finish('录制发生异常，保留已有文件')

    async def finish(self,reason):
        if not self.active:return
        end_elapsed=min(self.limit,max(0,self.clock()-self.started))
        self.active=False
        if self.task and self.task!=asyncio.current_task() and not self.task.done():
            self.task.cancel()
            try:await self.task
            except asyncio.CancelledError:pass
        try:
            if self.page and not self.page.is_closed() and end_elapsed<self.limit-.1:
                try:
                    from PIL import Image
                    png=await asyncio.wait_for(masked_page(self.page,self.cfg),min(.35,self.limit-end_elapsed))
                    image=Image.open(io.BytesIO(png)).convert('RGB').resize((WIDTH,HEIGHT))
                    buf=io.BytesIO();image.save(buf,format='JPEG',quality=70);self.last_jpeg=buf.getvalue()
                except (Exception,asyncio.TimeoutError):pass
            # Final frame may reuse the most recently masked page. Never exceed cap.
            if self.last_jpeg is None:
                image=self._status_image();buf=io.BytesIO();image.save(buf,format='JPEG');self.last_jpeg=buf.getvalue()
            elapsed=end_elapsed
            required=min(math.ceil(self.limit*FPS),max(1,math.ceil(elapsed*FPS)))
            while len(self.writer.frames)<required:self.writer.append(self.last_jpeg)
            self.writer.close()
            self.record.update(active=False,ended_at=self.record['started_at']+elapsed,reason=reason,
                               frames=len(self.writer.frames),duration=len(self.writer.frames)/FPS)
            self._save()
            self.log('重连录屏已保留：'+str(self.folder.relative_to(self.root)).replace('\\','/')+'；'+reason,kind='recording')
        finally:
            if not self.writer.closed:
                try:self.writer.close()
                except Exception:pass
            await minimize_page(self.page)
            if self.on_end:self.on_end()


def recover_recordings(root):
    for path in (Path(root)/'recordings').glob('*/*/record.json'):
        try:
            row=json.loads(path.read_text('utf-8'))
            if row.get('active'):
                row.update(active=False,reason='上次录制期间程序异常退出；保留已落盘画面，结束时间未知',interrupted=True)
                durable_write(path,json.dumps(row,ensure_ascii=False,indent=2).encode('utf-8'))
        except (OSError,ValueError):continue


def incident_files(root,ledger,outage):
    """Only existing files are listed, joined by outage/attempt identity."""
    root=Path(root);results=[]
    from outage_report import report_path
    report=report_path(root,ledger.account,outage['start'])
    if not outage.get('kind') and report.is_file():
        results.append(dict(path=report,type='断联诊断',time=outage['start'],detail='WiFi、网关、DNS、TCP/TLS 和认证过程'))
    with ledger._db() as db:
        attempts={r[0] for r in db.execute('SELECT id FROM attempts WHERE account=? AND ts>=? AND ts<=?',
                     (ledger.account,outage['start'],outage['observed_until']))}
        attempts.update(outage.get('attempt_ids',[]))
        events=db.execute("SELECT ts,kind,message FROM events WHERE account=? AND ts>=? AND ts<=? AND kind IN ('disconnected','retry','retry_result','paused','error','diagnostic','recording','recovered','action','preview_error') ORDER BY ts,id",
                     (ledger.account,outage['start'],outage['observed_until'])).fetchall()
    if any(kind in ('retry','retry_result','paused','error') for _,kind,_ in events):
        text='来自已落盘的历史数据库；非补造的截图或诊断文件。\n\n'+'\n'.join(datetime.fromtimestamp(ts).strftime('[%Y-%m-%d %H:%M:%S] ')+f'[{kind}] '+message for ts,kind,message in events)
        results.append(dict(path=ledger.path,type='事件日志',time=outage['start'],detail='本次断连已保存的重连、暂停和错误记录',inline=text))
    for path in (root/'diagnostics').glob('*/*/error.json'):
        try:
            row=json.loads(path.read_text('utf-8'))
            stamp=datetime.fromisoformat(row['time']).timestamp()
            if not outage['start']<=stamp<=outage['observed_until']:continue
            if row.get('attempt_id') is not None and row['attempt_id'] not in attempts:continue
            results.append(dict(path=path,type='错误日志',time=stamp,detail=row.get('detail','')))
            picture=path.parent/'page.png'
            if row.get('screenshot')=='page.png' and picture.exists():
                results.append(dict(path=picture,type='截图',time=stamp,detail=row.get('stage','')))
        except (OSError,ValueError,KeyError):continue
    for path in (root/'recordings').glob('*/*/record.json'):
        try:
            row=json.loads(path.read_text('utf-8'))
            if row.get('account')!=ledger.account or row.get('outage_start')!=outage['start']:continue
            video=path.parent/'reconnect.avi'
            if video.exists():results.append(dict(path=video,type='录屏',time=row['started_at'],detail=row.get('reason') or '正在录制'))
            results.append(dict(path=path,type='录制日志',time=row['started_at'],detail=row.get('reason') or '正在录制'))
        except (OSError,ValueError,KeyError):continue
    for path in (root/'actions').glob('*/*/steps.jsonl'):
        try:
            with path.open(encoding='utf-8') as stream:row=json.loads(stream.readline())
            if row.get('account')==ledger.account and row.get('outage_start')==outage['start']:
                results.append(dict(path=path,type='步骤日志',time=datetime.fromisoformat(row['time']).timestamp(),detail='本次尝试 #'+str(row['attempt_id'])+' 的逐步动作、耗时及错误'))
        except (OSError,ValueError,KeyError):continue
    return sorted(results,key=lambda r:(r['time'],r['type']),reverse=True)
