"""Read-only local service diagnostics. No login/logout or container mutations."""
import asyncio
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys

import httpx


async def command(*args,timeout=12,include_stderr=False):
    process=await asyncio.create_subprocess_exec(*map(str,args),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
    try:out,err=await asyncio.wait_for(process.communicate(),timeout)
    except BaseException:
        if process.returncode is None:process.kill();await process.wait()
        raise
    if process.returncode:raise ValueError('服务命令未成功，未更改服务状态。')
    return (out+(err if include_stderr else b'')).decode('utf8',errors='replace')


def docker_executable():
    found=shutil.which('docker')
    default=Path(os.getenv('ProgramFiles','C:/Program Files'))/'Docker/Docker/resources/bin/docker.exe'
    return found or (str(default) if default.is_file() else None)


async def service_status():
    docker=docker_executable()
    desktop={'id':'docker_desktop','installed':bool(docker),'running':None,'login_state':'not_checked',
             'login_message':'保留现有账号；Engine/容器运行不能证明 Desktop 登录。未读取或清理凭据。'}
    engine={'id':'docker_engine','installed':bool(docker),'running':False,'connected':False}
    container={'id':'grobid','container_name':'grobid','installed':False,'running':False,'port':8070,'health_url':'http://localhost:8070/api/isalive','connected':False}
    try:
        shell=shutil.which('powershell.exe') or shutil.which('pwsh.exe')
        if shell:
            desktop['running']=(await command(shell,'-NoProfile','-Command',"[bool](Get-Process 'Docker Desktop' -ErrorAction SilentlyContinue)")).strip().lower()=='true'
        if docker:
            version=json.loads(await command(docker,'version','--format','{{json .}}'))
            engine.update(running=bool(version.get('Server')),connected=bool(version.get('Server')),version=(version.get('Server') or {}).get('Version'))
            desktop['version']=(version.get('Server') or {}).get('Platform',{}).get('Name')
            status=json.loads(await command(docker,'inspect','grobid','--format','{{json .State}}'))
            container.update(installed=True,running=status.get('Running',False),state=status.get('Status'),oom_killed=status.get('OOMKilled',False))
            container['image']=(await command(docker,'inspect','grobid','--format','{{.Config.Image}}')).strip()
            container['ports']=(await command(docker,'port','grobid')).strip()
    except (ValueError,OSError,TimeoutError):
        engine['message']='未能完成全部 Docker 诊断，请检测 Engine 和容器。'
    try:
        async with httpx.AsyncClient(timeout=5,trust_env=False) as client:
            response=await client.get(container['health_url'])
            container['connected']=response.status_code==200 and response.text.strip().lower() in {'true','"true"'}
            container['http_status']=response.status_code
    except httpx.HTTPError:container['message']='GROBID 健康接口不可达。'
    redis={'id':'redis','optional':True,'installed':None,'running':False,'connected':False,'host':'127.0.0.1','port':6379,'message':'可选，当前科研流程不依赖Redis。安装未确认；只检测默认本地端口，不尝试密码或修改服务。'}
    writer=None
    try:
        reader,writer=await asyncio.wait_for(asyncio.open_connection('127.0.0.1',6379),2)
        writer.write(b'*1\r\n$4\r\nPING\r\n');await writer.drain()
        answer=await asyncio.wait_for(reader.readline(),2)
        redis.update(running=True,connected=answer.startswith(b'+PONG'),auth_required=answer.startswith(b'-NOAUTH'))
    except (OSError,TimeoutError):pass
    finally:
        if writer:writer.close();await writer.wait_closed()
    return [desktop,engine,container,redis]


async def service_logs(service):
    if service!='grobid' or not docker_executable():raise ValueError('当前仅提供现有 GROBID 容器的日志读取。')
    text=await command(docker_executable(),'logs','--tail','50','grobid',include_stderr=True)
    return {'service':service,'lines':['[credential line redacted]' if re.search(r'(?i)authorization|api[_ -]?key|access[_ -]?token|password|secret',line) else line for line in text[-20000:].splitlines()]}


def tool_inventory(store,parser_gateway):
    result=[{'engine':'pymupdf','installed':True,'version':importlib.metadata.version('PyMuPDF'),
             'installation_path':str(Path(importlib.util.find_spec('pymupdf').origin).parent),'python_executable':sys.executable,'enabled':True,'primary':False,
             'model_dir':'','model_status':'not_required','last_run':None}]
    root=store.directory/'validation/local-tools'
    for c in parser_gateway.configs():
        executable=parser_gateway.executable(c)
        package=executable.parent.parent/'Lib/site-packages'
        matches=list(package.glob(c['engine'].replace('-','_')+'-*.dist-info')) if package.is_dir() else []
        report=root/c['engine']/'summary.json'
        verification=json.loads(report.read_text(encoding='utf8')) if report.is_file() else None
        native=root/'docling-native/summary.json'
        native_test=json.loads(native.read_text(encoding='utf8')) if c['engine']=='docling' and native.is_file() else None
        files=Path(c.get('model_dir') or '.')
        entries=[str(p.relative_to(files)) for p in files.rglob('*') if p.is_file()] if c.get('model_dir') and files.is_dir() else []
        result.append({**c,'installed':bool(matches) if c['engine']!='grobid' else None,
            'version':matches[0].name.removesuffix('.dist-info').rsplit('-',1)[-1] if matches else None,
            'installation_path':str(package),'python_executable':str(executable),'model_files':entries[:100],
            'model_status':'files_present_not_runtime_proof' if entries else 'not_configured',
            'functional_test':verification,'native_test':native_test,'test_scope':'standalone real PDF validation; configuration and pipeline must match'})
        if c['engine']=='grobid':result[-1].update(python_executable=None,installation_path='Docker container: grobid',version='see service image',model_status='container_managed')
    return result
