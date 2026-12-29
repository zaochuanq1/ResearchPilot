"""Export saved research results without triggering analysis or changing reports."""
def full_markdown(study):
    r=study['result'];report=r.get('report') or {};approved=study['status']=='approved'
    lines=[f"# {report.get('title',study['request']['question'])}",f"审核状态：{'审核通过' if approved else '未通过正式审核 · 草稿'}",f"Study ID：{study['id']}",'## 研究问题',study['request']['question'],'## 研究范围',report.get('scope','未生成综合报告')]
    def claims(rows):
        return [f"- {c['text']} [{', '.join(c['evidence'])}]" for c in rows]
    lines+=['## 检索覆盖']
    for c in r.get('coverage',[]):lines.append(f"- {c.get('source')} · {c.get('query')} · {c.get('error') or str(c.get('count','未记录'))+'条'}")
    for p in r.get('paper_analyses',[]):
        if not p['approved']:continue
        a=p['analysis'];single=p.get('report') or {}
        lines += [f"## 单篇：{p['title']}",'单篇审核：通过','### 研究背景',a['background'],'### 方法',a['methods'],'### 研究发现',*claims(a['claims']),'### 实验条件与数据']
        for e in a['experiments']:
            conditions='；'.join(f'{k}={v}' for k,v in e['conditions'].items()) or '未提取'
            lines.append(f"- {e['group']}；{conditions}；{e['metric']}：{e['value']} {e['unit']} [{', '.join(e['evidence'])}]")
        lines+=['### 单篇报告',single.get('title',''),single.get('scope',''),*claims(single.get('conclusions',[])),
                '### 单篇报告局限',*['- '+s for s in single.get('limitations',[])],
                '### 单篇分析局限',*['- '+s for s in a.get('limitations',[])]]
    lines+=['## 跨论文比较']
    for row in (r.get('comparison') or {}).get('rows',[]):
        lines += [f"### {row['topic']}",f"可比性：{row['comparability']}",
                  f"可比状态：{row.get('comparability_status','未记录')}",
                  '关联论文：'+', '.join(row.get('paper_ids',[])),
                  '条件差异：',*['- '+d for d in row.get('condition_differences',[])],*claims(row['findings'])]
    lines+=['## 综合结论',*claims(report.get('conclusions',[])),'## 研究局限',*['- '+x for x in report.get('limitations',[])],'## 审核记录']
    for audit in r.get('audit_log',[]):
        lines.append(f"- {audit.get('phase')} / {audit.get('paper_id') or '综合'} / 批次{audit.get('cycle',0)}第{audit.get('attempt')}轮：{'通过' if audit['approved'] else '退回'}")
        lines += [f"  - {i.get('target','未指定')}：{i['reason']} [{', '.join(i.get('evidence',[]))}]" for i in audit.get('issues',[])]
    approved_ids={p['paper_id'] for p in r.get('paper_analyses',[]) if p['approved']}
    lines+=['## 实际纳入来源']
    for p in r.get('papers',[]):
        if p['id'] in approved_ids:lines.append(f"- {p['id']} · {p['title']} · "+' '.join(s['url'] for s in p.get('sources',[]) if s.get('url')))
    lines+=['## 未纳入原因']
    for pid,reason in r.get('user_exclusions',{}).items():lines.append(f'- {pid}：{reason}')
    for p in r.get('paper_analyses',[]):
        if not p['approved']:lines.append(f"- {p['title']}：单篇审核未通过，未将其未通过结论纳入本报告。")
    return '\n\n'.join(lines)+'\n'
