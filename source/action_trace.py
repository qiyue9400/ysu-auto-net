"""Append-only, fsynced actions, scoped to one outage and reserved attempt."""
from datetime import datetime
import json
import os
from pathlib import Path
import threading
import time
import uuid

from diagnostics import exception_info,safe_url
from safety import VERSION


class ActionTrace:
    def __init__(self,root,account,outage_start,attempt_id,log,*,report=None):
        self.log=log;self.seq=0;self.lock=threading.Lock();self.started=time.monotonic()
        self.report=report
        now=datetime.now();ident=now.strftime('%Y%m%d-%H%M%S-')+uuid.uuid4().hex[:8]
        self.path=Path(root)/'actions'/now.strftime('%Y-%m-%d')/ident/'steps.jsonl'
        self.path.parent.mkdir(parents=True,exist_ok=False)
        self.identity=dict(version=VERSION,account=account,outage_start=outage_start,attempt_id=attempt_id)
        self.event('开始记录本次重连','开始')

    def event(self,action,result='进行中',*,detail='',url='',error=None,elapsed=None):
        with self.lock:
            self.seq+=1
            row=dict(self.identity,seq=self.seq,time=datetime.now().astimezone().isoformat(),
                     elapsed=round(time.monotonic()-self.started,3),action=action,result=result,detail=detail)
            if url:row['url']=safe_url(url)
            if error:row['exception']=exception_info(error)
            if elapsed is not None:row['duration_ms']=round(elapsed*1000)
            raw=(json.dumps(row,ensure_ascii=False)+'\n').encode('utf-8')
            # No buffered batch: a crash may lose only the action not yet issued.
            with self.path.open('ab',buffering=0) as out:
                out.write(raw);os.fsync(out.fileno())
            summary=f"[尝试 #{self.identity['attempt_id']} 步骤 {self.seq}] {action}：{result}"
            if detail:summary+='；'+detail
            if row.get('url'):summary+='；'+row['url']
            if error:summary+='；'+type(error).__name__+' '+','.join(row['exception']['codes'])
            if self.log(summary,kind='action') is False:raise OSError('动作日志未能同步保存')
            if self.report and action in ('填写登录表单','账号密码请求安全检查','点击登录按钮','确认网络服务',
                                          '本次重连结束','核实当前网络服务','结束失败的入口页面'):
                self.report.record('认证流程',attempt_id=self.identity['attempt_id'],action=action,result=result,
                                   url=row.get('url'),duration_ms=row.get('duration_ms'))
            return row


def trace_text(path):
    lines=['逐步动作日志；每行独立写入并同步磁盘。未记录账号密码、Cookie 或 URL 查询参数。','']
    with Path(path).open(encoding='utf-8') as stream:
        for line in stream:
            try:r=json.loads(line)
            except ValueError:
                lines.append('末尾存在未写完的动作，保留此前完整记录。');break
            text=f"{r['seq']:03d}  {r['time']}  +{r['elapsed']:.3f}s\n{r['action']} → {r['result']}"
            if r.get('duration_ms') is not None:text+=f"（耗时 {r['duration_ms']} ms）"
            if r.get('detail'):text+='\n'+r['detail']
            if r.get('url'):text+='\n'+r['url']
            if r.get('exception'):text+='\n'+json.dumps(r['exception'],ensure_ascii=False)
            lines.extend((text,''))
    return '\n'.join(lines)
