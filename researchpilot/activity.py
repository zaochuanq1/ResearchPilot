"""Derive user-visible status only from saved events and checkpoints."""
import json
from datetime import datetime,timedelta


def activity(study,events):
    result=study['result'];calls={};starts={}
    titles={p['id']:p['title'] for p in result.get('papers',[])}
    for event in events:
        if event['step'] not in {'model_call','model_start'}:continue
        try:record=json.loads(event['message'])
        except ValueError:continue
        role=record.get('role')
        if not role:continue
        paper_id=record.get('paper_id');key=(paper_id,role);identity={'role':role,'paper_id':paper_id,'paper_title':titles.get(paper_id,'')}
        if event['step']=='model_start':
            if record.get('call_id'):starts[record['call_id']]=event['created']
            calls[key]={**identity,'state':'运行中' if study['status']=='running' else '已中断/取消，尚无完成记录',
                'started_at':event['created'],'ended_at':None,'elapsed_ms':None,'usage':{},'call_id':record.get('call_id')}
            continue
        elapsed=record.get('elapsed_ms',0)
        end=datetime.fromisoformat(event['created'])
        start=starts.get(record.get('call_id'),(end-timedelta(milliseconds=elapsed)).isoformat())
        calls[key]={**identity,'state':'成功' if record.get('ok') else '失败','ended_at':event['created'],
            'started_at':start,'elapsed_ms':elapsed,
            'usage':record.get('usage',{}),'http_status':record.get('http_status'),'error_kind':record.get('error_kind')}
    analyses={a['paper_id']:a for a in result.get('paper_analyses',[])}
    checkpoints=result.get('paper_checkpoints',{})
    papers=[]
    for paper in result.get('papers',[]):
        if paper['id'] not in result.get('included_paper_ids',[]):continue
        saved=analyses.get(paper['id']);checkpoint=checkpoints.get(paper['id'],{})
        papers.append({'id':paper['id'],'title':paper['title'],'full_text':paper['full_text'],
            'state':'审核通过' if saved and saved['approved'] else '审核未通过' if saved else '已有检查点' if checkpoint else '等待处理',
            'checkpoint':checkpoint.get('next'),'revision':checkpoint.get('version',0),'retry_cycle':checkpoint.get('retry_cycle',0),
            'saved_roles':list(checkpoint.get('role_outputs',{})), 'execution_error':checkpoint.get('execution_error')})
    return {'status':study['status'],'stage':result.get('active_stage'),'resume_node':result.get('resume_node'),
        'last_event':next((e for e in reversed(events) if e['step'] not in {'model_call','model_start','schema_validation','paper_worker_elapsed','paper_batch_elapsed'}),None),
        'calls':list(calls.values()),'papers':papers,'error':result.get('error',''),
        'note':'模型行按论文和角色显示最近一次实际调用；新调用有真实开始事件，旧记录开始时间按耗时计算。没有完成记录时不伪装成功。'}
