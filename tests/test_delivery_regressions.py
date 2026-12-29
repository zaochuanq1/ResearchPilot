import asyncio
import json
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from researchpilot.report_export import full_markdown
from researchpilot.sources import ToolRouter
from researchpilot.settings import Settings


class DeliveryRegressionTests(unittest.TestCase):
    def test_full_export_preserves_individual_report_limits_and_comparison_conditions(self):
        claim = {'text':'Synthetic finding','evidence':['fixture:1']}
        result = {'report':{'title':'Synthetic report','scope':'Synthetic scope','conclusions':[claim]},
            'paper_analyses':[{'paper_id':'fixture','title':'Synthetic paper','approved':True,
                'analysis':{'background':'Background','methods':'Methods','claims':[claim],'experiments':[], 'limitations':['Analysis limitation']},
                'report':{'title':'Individual report title','scope':'Single scope','conclusions':[claim],
                          'limitations':['Distinct limitation from the individual report']}}],
            'comparison':{'rows':[{'topic':'Evaluation','findings':[claim],'comparability':'Qualified',
                'comparability_status':'not_comparable','paper_ids':['fixture','second'],
                'condition_differences':['Distinct training and test splits across papers']}]}}
        text = full_markdown({'id':'study','status':'approved','request':{'question':'Synthetic question'},'result':result})
        for expected in ['Individual report title','Distinct limitation from the individual report',
                         'not_comparable','Distinct training and test splits across papers']:
            with self.subTest(field=expected):self.assertIn(expected, text)

    @unittest.skipUnless(shutil.which('node'), 'Existing Node.js required for the controlled browser-code fixture')
    def test_cnki_short_titles_survive_the_actual_browser_search_code(self):
        router = ToolRouter(Settings(Path('.')),SimpleNamespace(enabled_server=lambda _: {'config':{'args':['--extension']}}))
        async def browser_code(code, provider):
            # Execute the exact emitted JS with a Page API fixture, without HTTP or user sessions.
            harness = '''const anchors=[{innerText:'论宋江',href:'https://kns.cnki.net/detail/short',closest:()=>null},{innerText:'PDF',href:'https://kns.cnki.net/detail/navigation',closest:()=>null}];
            const target={url:()=> 'https://kns.cnki.net/',goto:async()=>({status:()=>200}),
              locator:()=>({first:()=>({waitFor:async()=>{}}),evaluateAll:async f=>f(anchors)})};
            const page={context:()=>({pages:()=>[target]})};
            const action=CODE;action(page).then(r=>process.stdout.write(JSON.stringify(r))).catch(()=>process.exit(1));'''.replace('CODE',code)
            completed = await asyncio.to_thread(subprocess.run,[shutil.which('node'),'-e',harness],capture_output=True,text=True,encoding='utf-8',timeout=15)
            self.assertEqual(completed.returncode,0)
            return json.loads(completed.stdout)
        with patch.object(router,'browser_code',side_effect=browser_code):
            papers = asyncio.run(router.browser_mcp_search('cnki','论宋江',12))
        self.assertEqual([p.title for p in papers],['论宋江'])
