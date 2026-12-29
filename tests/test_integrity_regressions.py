import asyncio
import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient

from researchpilot.app import create_app
from researchpilot.documents import PDFError, save_pdf
from researchpilot.mcp_gateway import MCPConnection, MCPGateway
from researchpilot.schema import Audit, Plan, Source, StudyRequest
from researchpilot.settings import Settings
from researchpilot.sources import SourceUnavailable, ToolRouter, paper_record
from researchpilot.storage import Store
from researchpilot.workflow import StudyWorkflow
from test_workbench import TestModel, sample_pdf


class PaperGateway:
    def __init__(self, stale_path=None):
        self.calls = []
        self.stale_path = stale_path

    async def call(self, server_id, tool, args):
        self.calls.append(server_id)
        if server_id == 'gone':
            raise ValueError('Previously configured server is unavailable')
        path = self.stale_path or Path(args['save_path']) / 'fixture.pdf'
        if self.stale_path is None:
            path.write_bytes(sample_pdf('Synthetic verified acquisition'))
        return SimpleNamespace(structuredContent={'result': str(path)}, content=[])


class IntegrityRegressionTests(unittest.TestCase):
    def test_research_search_preserves_cached_xml_and_acquisition_history(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));p = paper_record('sciencedirect', 'fixture', 'Synthetic XML paper', doi='10.1016/j.fixture')
            p.full_text = 'indexed';p.full_text_format = 'xml'
            p.acquisition_attempts = [{'channel': 'Elsevier API', 'ok': True}];s.put_paper(p)
            path = s.files / f'{p.id}.xml';path.write_text('<article>Preserved original</article>')
            fresh = paper_record('openalex', 'other-record', p.title, doi=p.doi)
            request = StudyRequest(question='Synthetic XML research', providers=['openalex'])
            sid = s.create_study(request)
            router = SimpleNamespace(search=AsyncMock(return_value=[fresh]))
            workflow = StudyWorkflow(s, sid, request, TestModel(), router, None, lambda: False)
            result = asyncio.run(workflow.search({'plan': Plan(questions=['Q'], queries=['Q'], inclusion=['Full text'])}))
            saved = s.paper(p.id)
            self.assertEqual(saved.full_text_format, 'xml')
            self.assertEqual(saved.full_text, 'indexed')
            self.assertEqual(saved.acquisition_attempts, p.acquisition_attempts)
            self.assertEqual(result['papers'][0].full_text_format, 'xml')
            self.assertEqual(path.read_text(), '<article>Preserved original</article>')

    def test_corrupt_cached_pdf_is_repaired_and_original_bytes_are_backed_up(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));p = paper_record('openalex', 'fixture', 'Synthetic damaged cache')
            p.full_text = 'failed';s.put_paper(p)
            path = s.files / f'{p.id}.pdf';path.write_bytes(b'corrupt previous download')
            content = sample_pdf('Synthetic repaired PDF')
            saved = save_pdf(s, content, 'fixture.pdf', p)
            self.assertEqual(saved.full_text, 'available')
            self.assertEqual(path.read_bytes(), content)
            backups = list(s.files.glob(f'{p.id}.invalid-*.pdf'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), b'corrupt previous download')

    def test_valid_original_pdf_is_not_replaced_by_a_new_response(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));p = save_pdf(s, sample_pdf('Original synthetic PDF'), 'fixture.pdf')
            path = s.files / f'{p.id}.pdf';original = path.read_bytes()
            save_pdf(s, sample_pdf('Different response'), 'new.pdf', p)
            self.assertEqual(path.read_bytes(), original)

    def test_available_label_does_not_skip_recovery_of_a_corrupt_pdf(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));p = paper_record('openalex', 'fixture', 'Synthetic cache recovery')
            p.full_text = 'available';p.sources[0].mcp_server_id = 'good';s.put_paper(p)
            path = s.files / f'{p.id}.pdf';path.write_bytes(b'not a PDF')
            request = StudyRequest(question='Synthetic cache recovery', providers=['paper_mcp'])
            sid = s.create_study(request);s.update_study(sid, papers=[p.model_dump()])
            gateway = PaperGateway();router = ToolRouter(Settings(Path(folder)), gateway)
            workflow = StudyWorkflow(s, sid, request, object(), router, None, lambda: False)
            asyncio.run(workflow.acquire([p.id]))
            self.assertEqual(gateway.calls, ['good'])
            self.assertTrue(path.read_bytes().startswith(b'%PDF'))
            self.assertTrue(s.paper(p.id).acquisition_attempts[-1]['ok'])

    def test_paper_mcp_does_not_accept_conflicting_doi_just_because_title_matches(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));p = paper_record('openalex', 'fixture', 'A shared paper title', doi='10.1234/expected')
            wrong = paper_record('openalex', 'wrong', p.title, doi='10.1234/other')
            wrong.sources[0].mcp_server_id = 'good'
            gateway = PaperGateway();router = ToolRouter(Settings(Path(folder)), gateway)
            with patch.object(router, 'paper_mcp_search', new=AsyncMock(return_value=[wrong])):
                with self.assertRaises(SourceUnavailable):
                    asyncio.run(router.acquire_via_mcp(s, p))
            self.assertEqual(gateway.calls, [])

    def test_paper_mcp_does_not_reuse_an_old_shared_download_path(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));p = paper_record('openalex', 'fixture', 'Synthetic requested paper')
            p.sources[0].mcp_server_id = 'good'
            old_dir = s.directory / 'mcp-downloads';old_dir.mkdir()
            stale = old_dir / 'earlier.pdf';stale.write_bytes(sample_pdf('Different earlier paper'))
            router = ToolRouter(Settings(Path(folder)), PaperGateway(stale))
            with self.assertRaises(PDFError):
                asyncio.run(router.acquire_via_mcp(s, p))
            self.assertIsNone(s.paper(p.id))
            self.assertTrue(stale.is_file())

    def test_one_stale_paper_mcp_source_does_not_block_another_valid_source(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));p = paper_record('openalex', 'fixture', 'Synthetic multi-source paper')
            p.sources[0].mcp_server_id = 'gone'
            p.sources.append(Source(provider='arxiv', external_id='fixture', mcp_server_id='good'))
            gateway = PaperGateway();router = ToolRouter(Settings(Path(folder)), gateway)
            saved = asyncio.run(router.acquire_via_mcp(s, p))
            self.assertEqual(saved.full_text, 'available')
            self.assertEqual(gateway.calls, ['gone', 'good'])

    def test_disabling_a_discovered_tool_invalidates_cached_source_readiness(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));gateway = MCPGateway(s)
            server = gateway.configure(MCPConnection(name='Synthetic Paper MCP', purpose='paper', command='not-executed'))
            server['tools'] = [{'name': 'search_papers', 'enabled': True}];gateway.persist(server)
            router = ToolRouter(Settings(Path(folder)), gateway)
            state = {'ready': True, 'mode': 'mcp', 'fingerprint': router.source_fingerprint('paper_mcp')}
            with s.connect() as db:db.execute('INSERT INTO source_states VALUES (?,?)', ('paper_mcp', json.dumps(state)))
            gateway.toggle_tool(server['id'], 'search_papers', False)
            self.assertFalse(router.source_states()['paper_mcp']['ready'])

    def test_legacy_mcp_endpoint_tool_and_credential_changes_invalidate_fingerprint(self):
        base = Settings(Path('.'), mcp_url='https://example.test/one', mcp_tool='search', mcp_token='fixture-only')
        fingerprint = ToolRouter(base).source_fingerprint('cnki')
        for change in [{'mcp_url': 'https://example.test/two'}, {'mcp_tool': 'other'}, {'mcp_token': 'changed-fixture'}]:
            with self.subTest(change=next(iter(change))):
                self.assertNotEqual(fingerprint, ToolRouter(replace(base, **change)).source_fingerprint('cnki'))

    def test_nested_comparison_feedback_returns_to_comparison_instead_of_only_synthesis(self):
        audit = Audit(approved=False, issues=[{'reason': 'Condition mismatch', 'target': 'comparison.rows[0].findings', 'evidence': []}])
        self.assertEqual(StudyWorkflow.after_final({'report_audit': audit, 'report_version': 1}), 'comparison')
        report_only = Audit(approved=False, issues=[{'reason': 'Revise wording', 'target': 'synthesis.conclusions[0]', 'evidence': []}])
        self.assertEqual(StudyWorkflow.after_final({'report_audit': report_only, 'report_version': 1}), 'synthesis')

    def test_report_retry_api_routes_nested_comparison_feedback_without_rerunning_papers(self):
        with tempfile.TemporaryDirectory() as folder:
            s = Store(Path(folder));sid = s.create_study(StudyRequest(question='Synthetic retry routing'))
            single = [{'paper_id': 'fixture-paper', 'approved': True}]
            report = {'title':'Synthetic report','scope':'Fixture','conclusions':[],'limitations':[]}
            s.update_study(sid, status='review_failed', paper_analyses=single, report=report,
                comparison={'rows':[]}, plan={'questions':['Q'],'queries':['Q'],'inclusion':['Full text']},
                report_audit={'approved':False,'issues':[{'target':'comparison.rows[0]','reason':'Conditions conflict','evidence':[]}]})
            graph = SimpleNamespace(ainvoke=AsyncMock(return_value={'status':'review_failed'}))
            with patch.object(StudyWorkflow, 'build', return_value=graph), TestClient(create_app(Settings(Path(folder)), model=object())) as c:
                self.assertEqual(c.post(f'/api/studies/{sid}/retry-report').status_code, 202)
                for _ in range(100):
                    if graph.ainvoke.await_count: break
                    time.sleep(.01)
                self.assertEqual(graph.ainvoke.call_args.args[0]['resume_node'], 'comparison')
            self.assertEqual(s.study(sid)['result']['paper_analyses'], single)
            self.assertEqual(s.study(sid)['result']['report_checkpoint_history'][0]['report'], report)
