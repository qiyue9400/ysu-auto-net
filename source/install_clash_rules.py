"""Explicitly authorized installer; PyYAML is a build tool, not an app dependency."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import yaml

from proxy_guard import CLASH_DIR,api
from diagnostics import durable_write


def install(root,node,core):
    folder=Path(os.environ['APPDATA'])/CLASH_DIR
    script=folder/'profiles/Script.js';runtime=folder/'clash-verge.yaml'
    backup=Path(root)/'backups'/('clash_before_v3.7_'+datetime.now().strftime('%Y%m%d_%H%M%S'))
    backup.mkdir(parents=True,exist_ok=False)
    original=script.read_bytes();original_runtime=runtime.read_bytes()
    for source in (script,runtime,folder/'verge.yaml',folder/'profiles.yaml'):
        shutil.copy2(source,backup/source.name)
    source=Path(__file__).parent/'clash-campus-direct.js'
    text=original.decode('utf-8-sig')
    marker='YSU-AUTONET-MANAGED-v3.7'
    if marker not in text:
        if len(re.findall(r'\bfunction\s+main\s*\(',text))!=1:raise ValueError('无法安全合并已有全局脚本，原配置未更改')
        text=re.sub(r'\bfunction\s+main\s*\(', 'function ysuPreviousMain(',text,count=1)
        text+='\n'+source.read_text('utf-8')+'\nfunction main(config, profileName) { return ysuCampusDirect(ysuPreviousMain(config, profileName)); }\n'
    config=yaml.safe_load(original_runtime)
    live=api(folder,'/configs')
    config['mode']=live.get('mode',config.get('mode','rule'))
    config.setdefault('tun',{})['enable']=bool(live.get('tun',{}).get('enable',config.get('tun',{}).get('enable',False)))
    rollback=backup/'rollback-live.yaml'
    rollback.write_text(yaml.safe_dump(config,allow_unicode=True,sort_keys=False),'utf-8')
    # Run the same script the GUI will run after subscription updates.
    runner="const fs=require('fs'),vm=require('vm');const ctx={};vm.createContext(ctx);vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),ctx);process.stdout.write(JSON.stringify(ctx.main(JSON.parse(fs.readFileSync(0,'utf8')),'YSU install')));"
    staged=backup/'Script.managed.js';staged.write_text(text,'utf-8')
    changed=json.loads(subprocess.run([str(node),'-e',runner,str(staged)],input=json.dumps(config).encode(),capture_output=True,check=True,timeout=10).stdout)
    if changed.get('mode')!=config.get('mode') or changed.get('tun',{}).get('enable')!=config.get('tun',{}).get('enable'):
        raise ValueError('脚本意外改变代理模式')
    managed=backup/'campus-managed.yaml';managed.write_text(yaml.safe_dump(changed,allow_unicode=True,sort_keys=False),'utf-8')
    checked=subprocess.run([str(core),'-t','-d',str(folder),'-f',str(managed)],capture_output=True,timeout=30)
    if checked.returncode:raise RuntimeError('Mihomo 配置校验失败，原配置未更改')
    applied=False
    try:
        durable_write(script,text.encode('utf-8'))
        applied=True
        api(folder,'/configs?force=true','PUT',{'payload':managed.read_text('utf-8')})
        rules=api(folder,'/rules').get('rules',[])[:2]
        if len(rules)!=2 or any(r.get('proxy')!='DIRECT' for r in rules):raise RuntimeError('直连规则未生效')
        if [r.get('payload') for r in rules]!=['ysu.edu.cn','124.124.124.124/32']:raise RuntimeError('直连规则内容不匹配')
        if api(folder,'/configs').get('tun',{}).get('enable')!=config.get('tun',{}).get('enable'):raise RuntimeError('TUN 模式未保留')
    except BaseException:
        durable_write(script,original)
        if applied:api(folder,'/configs?force=true','PUT',{'payload':rollback.read_text('utf-8')})
        raise
    record=dict(backup=str(backup),rules_verified=True,tun_preserved=config.get('tun',{}).get('enable'),
                persistent_script=str(script),subscription_updates_preserve_rules=True)
    (backup/'result.json').write_text(json.dumps(record,ensure_ascii=False,indent=2),'utf-8')
    print(json.dumps(record,ensure_ascii=False))
    return record


if __name__=='__main__':install(*map(Path,sys.argv[1:4]))
