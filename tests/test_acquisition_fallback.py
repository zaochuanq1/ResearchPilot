import asyncio
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from researchpilot.app import create_app
from researchpilot.documents import save_pdf
from researchpilot.schema import StudyRequest
from researchpilot.settings import Settings
from researchpilot.sources import ToolRouter, SourceUnavailable, academic_domain, paper_record
from researchpilot.storage import Store
from researchpilot.workflow import StudyWorkflow
from test_workbench import sample_pdf


class DownloadGateway:
    """Protocol fixture only: no website, model, user session or network."""
    def __init__(self, directory, authorized=('cnki',)):
        self.authorized = authorized
        self.calls = []
        self.server_config = {'id': 'browser-fixture', 'config': {
            'purpose': 'browser', 'keep_alive': True, 'args': ['--extension'],
            'chrome_download_dir': str(directory)},
            'tools': [{'name': 'browser_run_code', 'enabled': True}]}

    def enabled_server(self, purpose):
        assert purpose == 'browser'
        return self.server_config

    def require_browser_authorization(self, server, provider):
        if provider not in self.authorized:
            raise ValueError('Chrome 尚未授权所需学术标签页，请先连接和手动授权。')

    async def call(self, server_id, tool, arguments):
        self.calls.append(arguments['code'])
        match = re.search(r'await download\.saveAs\(("[^\n]+")\);', arguments['code'])
        assert match, 'Only the controlled PDF-download operation is expected'
        Path(json.loads(match.group(1))).write_bytes(sample_pdf('Synthetic fallback test paper'))
        return SimpleNamespace(structuredContent={'ok': True}, content=[])


class AcquisitionFallbackTests(unittest.TestCase):
    def setup_case(self, directory, providers=('cnki', 'paper_mcp')):
        store = Store(Path(directory))
        paper = paper_record('openalex', 'metadata-only', 'Synthetic fallback test paper',
                             url='https://openalex.org/W123')
        store.put_paper(paper)
        request = StudyRequest(question='Fallback routing test', providers=list(providers))
        sid = store.create_study(request)
        store.update_study(sid, status='waiting_parse', papers=[paper.model_dump()], included_paper_ids=[paper.id])
        gateway = DownloadGateway(Path(directory))
        router = ToolRouter(Settings(Path(directory)), gateway)
        workflow = StudyWorkflow(store, sid, request, object(), router, None, lambda: False)
        return store, paper, sid, gateway, router, workflow

    def matched(self, provider='cnki'):
        url = 'https://kns.cnki.net/detail/fixture' if provider == 'cnki' else 'https://www.sciencedirect.com/science/article/pii/FIXTURE'
        return paper_record(provider, url, 'Synthetic fallback test paper', url=url)

    def test_missing_article_link_falls_back_to_authorized_title_search_and_pdf(self):
        with tempfile.TemporaryDirectory() as folder:
            store, paper, sid, gateway, router, workflow = self.setup_case(folder)
            with patch.object(router, 'acquire_via_mcp', new=AsyncMock(side_effect=SourceUnavailable('Paper MCP 未取得 PDF。'))) as mcp, patch.object(router, 'browser_mcp_search', new=AsyncMock(return_value=[self.matched()])) as search:
                asyncio.run(workflow.acquire([paper.id]))
            saved = store.paper(paper.id)
            self.assertEqual(saved.full_text, 'available')
            self.assertEqual(saved.id, paper.id)
            self.assertEqual([a['channel'] for a in saved.acquisition_attempts], ['Paper MCP', 'Browser MCP'])
            self.assertTrue(saved.acquisition_attempts[-1]['ok'])
            self.assertEqual(saved.acquisition_attempts[-1]['provider'], 'cnki')
            search.assert_awaited_once_with('cnki', paper.title, 12)
            self.assertEqual(len(gateway.calls), 1)
            self.assertTrue((store.files / f'{paper.id}.pdf').read_bytes().startswith(b'%PDF'))
            self.assertEqual(store.fragments([paper.id]), [])  # Parsing still needs user confirmation.
            self.assertEqual(mcp.await_count, 1)

    def test_retry_prioritizes_unattempted_browser_before_failed_paper_mcp(self):
        with tempfile.TemporaryDirectory() as folder:
            store, paper, _, _, router, workflow = self.setup_case(folder)
            paper.acquisition_attempts = [{'channel': 'Paper MCP', 'ok': False, 'reason': 'Previous failure'}]
            paper.full_text = 'failed';store.put_paper(paper)
            with patch.object(router, 'acquire_via_mcp', new=AsyncMock()) as mcp, patch.object(router, 'browser_mcp_search', new=AsyncMock(return_value=[self.matched()])):
                asyncio.run(workflow.acquire([paper.id]))
            mcp.assert_not_awaited()
            self.assertTrue(store.paper(paper.id).acquisition_attempts[-1]['ok'])
            self.assertEqual(len(store.paper(paper.id).acquisition_attempts), 2)

    def test_browser_only_retry_api_skips_paper_and_keeps_original_plan(self):
        with tempfile.TemporaryDirectory() as folder:
            store, paper, sid, _, router, _ = self.setup_case(folder)
            store.update_study(sid, plan={'queries': ['preserved']})
            with patch.object(router, 'acquire_via_mcp', new=AsyncMock()) as mcp, patch.object(router, 'browser_mcp_search', new=AsyncMock(return_value=[self.matched()])), TestClient(create_app(Settings(Path(folder)), model=object(), router=router)) as c:
                self.assertEqual(c.post(f'/api/studies/{sid}/retry-fulltext', json={'channel': 'browser'}).status_code, 202)
                for _ in range(100):
                    study = c.get(f'/api/studies/{sid}').json()
                    if study['status'] == 'waiting_parse': break
                    time.sleep(.01)
                self.assertEqual(study['status'], 'waiting_parse')
                self.assertEqual(study['result']['plan']['queries'], ['preserved'])
                self.assertEqual(store.paper(paper.id).full_text, 'available')
            mcp.assert_not_awaited()

    def test_browser_retry_cannot_add_an_unselected_website(self):
        with tempfile.TemporaryDirectory() as folder:
            store, _, sid, _, router, _ = self.setup_case(folder, ('paper_mcp',))
            with TestClient(create_app(Settings(Path(folder)), model=object(), router=router)) as c:
                self.assertEqual(c.post(f'/api/studies/{sid}/retry-fulltext', json={'channel': 'browser'}).status_code, 409)
                self.assertEqual(c.post(f'/api/studies/{sid}/retry-fulltext', json={'channel': 'unknown'}).status_code, 422)
            self.assertEqual(store.study(sid)['status'], 'waiting_parse')

    def test_unapproved_browser_does_not_search_or_download(self):
        with tempfile.TemporaryDirectory() as folder:
            _, paper, _, gateway, router, _ = self.setup_case(folder)
            gateway.authorized = ()
            with patch.object(router, 'browser_mcp_search', new=AsyncMock()) as search:
                with self.assertRaisesRegex(SourceUnavailable, '尚未授权'):
                    asyncio.run(router.resolve_browser_source(paper, 'cnki'))
            search.assert_not_awaited();self.assertEqual(gateway.calls, [])

    def test_same_title_conflicting_doi_and_unsafe_host_are_not_downloaded(self):
        with tempfile.TemporaryDirectory() as folder:
            _, paper, _, gateway, router, _ = self.setup_case(folder)
            paper.doi = '10.1234/expected'
            mismatch = self.matched().model_copy(update={'doi': '10.1234/other'})
            spoof = self.matched().model_copy(deep=True)
            spoof.sources[0].url = 'https://cnki.net.example.test/detail'
            self.assertIsNone(academic_domain(spoof.sources[0].url))
            with patch.object(router, 'browser_mcp_search', new=AsyncMock(return_value=[mismatch, spoof])):
                with self.assertRaisesRegex(SourceUnavailable, '未找到'):
                    asyncio.run(router.resolve_browser_source(paper, 'cnki'))
            self.assertEqual(gateway.calls, [])

    def test_no_matching_cnki_result_continues_to_other_selected_browser_site(self):
        with tempfile.TemporaryDirectory() as folder:
            store, paper, _, gateway, router, workflow = self.setup_case(folder, ('cnki', 'sciencedirect_browser'))
            gateway.authorized = ('cnki', 'sciencedirect')
            async def search(provider, query, limit):
                return [] if provider == 'cnki' else [self.matched('sciencedirect')]
            with patch.object(router, 'acquire_via_mcp', new=AsyncMock(side_effect=SourceUnavailable('No open PDF'))), patch.object(router, 'browser_mcp_search', new=AsyncMock(side_effect=search)):
                asyncio.run(workflow.acquire([paper.id], 'browser'))
            attempts = store.paper(paper.id).acquisition_attempts
            self.assertEqual([a['provider'] for a in attempts], ['cnki', 'sciencedirect'])
            self.assertFalse(attempts[0]['ok']);self.assertTrue(attempts[1]['ok'])

    def test_existing_full_text_is_reused_without_any_download(self):
        with tempfile.TemporaryDirectory() as folder:
            store, paper, _, _, router, workflow = self.setup_case(folder)
            save_pdf(store, sample_pdf('Synthetic saved paper'), 'fixture.pdf', paper)
            with patch.object(router, 'acquire_via_mcp', new=AsyncMock()) as mcp, patch.object(router, 'browser_full_text', new=AsyncMock()) as browser:
                asyncio.run(workflow.acquire([paper.id], 'browser'))
            mcp.assert_not_awaited();browser.assert_not_awaited()
