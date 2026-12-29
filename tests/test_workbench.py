import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import pymupdf
from fastapi.testclient import TestClient

from researchpilot.app import create_app
from researchpilot.schema import Analysis, Audit, Comparison, Gaps, Plan, Report, Screening, StudyRequest
from researchpilot.settings import Settings
from researchpilot.sources import merge_papers, paper_record
from researchpilot.storage import Store


def sample_pdf(text: str) -> bytes:
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((60, 75), text)
        return pdf.tobytes()


class TestModel:
    """Deterministic responses for testing the workflow, never used by the app runner."""

    def __init__(self):
        self.calls = []

    async def ask(self, role, instruction, payload, response_type):
        self.calls.append(role)
        if response_type is Plan:
            return Plan(questions=["What happened at pH 7?"], queries=["electrocoagulation"], inclusion=["Full text"])
        if response_type is Screening:
            return Screening(relevant_paper_ids=[paper["id"] for paper in payload["papers"]])
        evidence = payload["evidence"][0]["id"]
        if response_type is Analysis:
            value = "50" if payload["feedback"] else "90"
            return Analysis(background="Toy example", methods="pH 7", claims=[{"text": "pH 7", "evidence": [evidence]}],
                            experiments=[{"group": "G1", "conditions": {"pH": "7"}, "metric": "Removal", "value": value,
                                          "unit": "%", "evidence": [evidence]}], limitations=["One group"])
        if response_type is Audit:
            if role == "Reviewer（单篇）" and payload["analysis"]["experiments"][0]["value"] == "90":
                return Audit(approved=False, issues=[{"reason": "50% was reported, not 90%", "evidence": [evidence], "target": "paper_analysis"}])
            return Audit(approved=True, issues=[])
        if response_type is Comparison:
            return Comparison(rows=[])
        if response_type is Gaps:
            return Gaps(scope="Only one toy paper", findings=[])
        if response_type is Report:
            reference = "fabricated:99" if not payload["feedback"] else evidence
            return Report(title="Toy report", scope="One paper", conclusions=[{"text": "50% was reported", "evidence": [reference]}], limitations=[])
        raise AssertionError(response_type)


class TestRouter:
    async def search(self, provider, query, request):
        return [paper_record(provider, "result-1", "Record without full text", doi="10.1234/example")]


class EmptyOutputModel(TestModel):
    def __init__(self, empty_type):
        super().__init__()
        self.empty_type = empty_type

    async def ask(self, role, instruction, payload, response_type):
        if response_type is Audit:
            return Audit(approved=True, issues=[])
        if response_type is Analysis and self.empty_type is Analysis:
            return Analysis(background="", methods="", claims=[], experiments=[], limitations=[])
        if response_type is Report and self.empty_type is Report and role == "Synthesis":
            return Report(title="Empty report", scope="", conclusions=[], limitations=[])
        return await super().ask(role, instruction, payload, response_type)


class ComparisonModel(TestModel):
    async def ask(self, role, instruction, payload, response_type):
        if response_type is Comparison:
            findings = [row["analysis"]["claims"][0] for row in payload["analyses"]]
            return Comparison(rows=[{"topic": "pH", "findings": findings, "comparability": "Same pH"}])
        return await super().ask(role, instruction, payload, response_type)


class RelevanceModel(TestModel):
    async def ask(self, role, instruction, payload, response_type):
        if response_type is Screening:
            return Screening(relevant_paper_ids=[paper["id"] for paper in payload["papers"] if "Red Chamber" in paper["title"]])
        return await super().ask(role, instruction, payload, response_type)


class WorkbenchTest(unittest.TestCase):
    def wait_for_status(self, client, study_id, expected):
        for _ in range(150):
            study = client.get(f"/api/studies/{study_id}").json()
            if study["status"] == expected:
                return study
            if study["status"] in {"error", "cancelled"}:
                self.fail(str(study))
            time.sleep(0.03)
        self.fail(f"Did not reach {expected}: {study}")

    def test_evidence_lookup_uses_actual_id_not_paper_prefix(self):
        from researchpilot.documents import index_pdf
        from researchpilot.schema import Fragment
        with tempfile.TemporaryDirectory() as folder:
            settings=Settings(Path(folder)); store=Store(settings.data)
            paper=index_pdf(store,sample_pdf('A source statement'),'sample.pdf')
            source=store.fragments([paper.id])[0][0]
            interpretation=Fragment(id='vision:synthetic-id',paper_id=paper.id,page=1,bbox=(20,20,100,100),kind='figure',origin='model_interpretation',text='Synthetic test interpretation',metadata={'verified':False})
            store.append_evidence([interpretation])
            with TestClient(create_app(settings,model=TestModel())) as client:
                for item in (source,interpretation):
                    r=client.get('/api/evidence/'+item.id)
                    self.assertEqual(r.status_code,200)
                    self.assertEqual(r.json()['paper_id'],paper.id)
                    self.assertEqual(r.json()['id'],item.id)
                    self.assertEqual(r.json()['origin'],item.origin)
                self.assertEqual(client.get('/api/evidence/vision:missing').status_code,404)
                self.assertTrue(client.get(f'/api/papers/{paper.id}/evidence').json())

    def test_user_can_restore_rejected_paper_and_confirm_parse_after_restart(self):
        class SearchStub:
            async def search(self, provider, query, request):
                return [paper_record(provider, "1", "Australian creative writing")]

        with tempfile.TemporaryDirectory() as folder:
            settings = Settings(Path(folder))
            with TestClient(create_app(settings, model=RelevanceModel(), router=SearchStub())) as client:
                created = client.post("/api/studies", json={"question": "Find Chinese classical novels", "providers": ["openalex"]}).json()
                study_id = created["id"]
                self.wait_for_status(client, study_id, "waiting_plan")
                client.post(f"/api/studies/{study_id}/confirm-plan")
                study = self.wait_for_status(client, study_id, "waiting_papers")
                self.assertEqual(study["result"]["recommended_paper_ids"], [])
                paper_id = study["result"]["papers"][0]["id"]
                self.assertEqual(client.post(f"/api/studies/{study_id}/confirm-papers", json={"paper_ids": ["unrelated-id"]}).status_code, 422)
                self.assertEqual(client.post(f"/api/studies/{study_id}/confirm-papers", json={"paper_ids": [paper_id]}).status_code, 202)
                self.wait_for_status(client, study_id, "waiting_parse")
                self.assertEqual(client.post(f"/api/studies/{study_id}/confirm-parse", json={"paper_ids": [paper_id]}).status_code, 422)
                self.assertEqual(client.get(f"/api/papers/{paper_id}/evidence").json(), [])
            with TestClient(create_app(settings, model=TestModel())) as client:
                study = client.get(f"/api/studies/{study_id}").json()
                self.assertEqual(study["status"], "waiting_parse")
                self.assertEqual(study["result"]["included_paper_ids"], [paper_id])

    def test_failed_paper_waits_for_explicit_scope_confirmation_and_reuses_approved_analysis(self):
        class FailureModel(TestModel):
            async def ask(self, role, instruction, payload, response_type):
                if role in {"Paper Analysis", "Method & Data"} and payload["paper"]["title"] == "second":
                    raise RuntimeError("Injected model failure")
                return await super().ask(role, instruction, payload, response_type)

        with tempfile.TemporaryDirectory() as folder:
            model = FailureModel()
            with TestClient(create_app(Settings(Path(folder)), model=model)) as client:
                ids = [client.post("/api/papers", files={"file": (f"{name}.pdf", sample_pdf(text), "application/pdf")}).json()["id"]
                       for name, text in [("first", "G1 pH 7: Removal 50%"), ("second", "G2 pH 7: Removal 50%")]]
                created = client.post("/api/studies", json={"question": "Compare removal at pH 7", "paper_ids": ids}).json()
                study_id = created["id"]
                study = self.wait_study(client, study_id)
                self.assertEqual(study["status"], "waiting_review")
                self.assertNotIn("report", study["result"])
                self.assertEqual([row["approved"] for row in study["result"]["paper_analyses"]], [True, False])
                calls = model.calls.count("Paper Analysis")
                self.assertEqual(client.post(f"/api/studies/{study_id}/confirm-partial").status_code, 202)
                study = self.wait_study(client, study_id)
                self.assertEqual(study["status"], "approved")
                self.assertEqual(model.calls.count("Paper Analysis"), calls)
                self.assertIn("second", study["result"]["report"]["scope"])
                self.assertIn("未纳入论文", study["result"]["report"]["scope"])
                citations = [ref for claim in study["result"]["report"]["conclusions"] for ref in claim["evidence"]]
                self.assertTrue(all(ref.startswith(ids[0] + ":") for ref in citations))

    def wait_study(self, client, study_id):
        for _ in range(100):
            study = client.get(f"/api/studies/{study_id}").json()
            if study["status"] == "waiting_plan":
                self.assertIn("plan", study["result"])
                self.assertNotIn("coverage", study["result"])
                self.assertEqual(client.post(f"/api/studies/{study_id}/confirm-plan").status_code, 202)
                self.assertEqual(client.post(f"/api/studies/{study_id}/confirm-plan").status_code, 409)
                continue
            if study["status"] == "waiting_papers":
                ids = study["result"]["recommended_paper_ids"]
                self.assertNotIn("paper_analyses", study["result"])
                self.assertEqual(client.post(f"/api/studies/{study_id}/confirm-papers", json={"paper_ids": ids}).status_code, 202)
                continue
            if study["status"] == "waiting_parse":
                ids = [paper["id"] for paper in study["result"]["papers"]
                       if paper["id"] in study["result"]["included_paper_ids"] and paper["full_text"] in {"available", "indexed"}]
                if not ids:
                    return study
                self.assertEqual(client.post(f"/api/studies/{study_id}/confirm-parse", json={"paper_ids": ids}).status_code, 202)
                continue
            if study["status"] not in {"queued", "running"}:
                return study
            time.sleep(0.03)
        self.fail(f"Study did not finish: {study}")

    def test_scoped_evidence_and_bounded_review(self):
        with tempfile.TemporaryDirectory() as folder:
            model = TestModel()
            with TestClient(create_app(Settings(Path(folder)), model=model)) as client:
                first = client.post("/api/papers", files={"file": ("first.pdf", sample_pdf("G1 pH 7: Removal 50%"), "application/pdf")})
                second = client.post("/api/papers", files={"file": ("second.pdf", sample_pdf("G2 pH 10: Removal 90%"), "application/pdf")})
                self.assertEqual(first.status_code, 201)
                self.assertEqual(second.status_code, 201)
                paper_id = first.json()["id"]
                self.assertNotEqual(paper_id, second.json()["id"])
                self.assertEqual(client.get(f"/api/papers/{paper_id}/evidence").json(), [])
                response = client.post("/api/studies", json={"question": "Compare removal at pH 7", "paper_ids": [paper_id]})
                self.assertEqual(response.status_code, 202)
                study_id = response.json()["id"]
                study = self.wait_study(client, study_id)
                self.assertEqual(study["status"], "approved")
                stream = client.get(f"/api/studies/{study_id}/events").text
                self.assertIn('event: done\ndata: "approved"', stream)
                fragments = client.get(f"/api/papers/{paper_id}/evidence").json()
                self.assertTrue(all(item["paper_id"] == paper_id and "90%" not in item["text"] for item in fragments))
                audit = study["result"]["audit_log"]
                self.assertEqual([(entry["phase"], entry["approved"]) for entry in audit],
                                 [("paper", False), ("paper", True), ("final", False), ("final", True)])
                self.assertEqual(model.calls.count("Comparison"), 0)
                self.assertEqual(study["result"]["paper_analyses"][0]["analysis"]["experiments"][0]["value"], "50")
                self.assertEqual(study["result"]["report"]["conclusions"][0]["evidence"], [fragments[0]["id"]])
                self.assertEqual(client.get(f"/api/papers/{paper_id}/pdf").headers["content-type"], "application/pdf")

    def test_comparison_preserves_citations_from_both_approved_papers(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(Settings(Path(folder)), model=ComparisonModel())
            with TestClient(app) as client:
                paper_ids = []
                references = []
                for group in ("G1", "G2"):
                    pdf = sample_pdf(f"{group} pH 7: Removal 50%")
                    upload = client.post("/api/papers", files={"file": (f"{group}.pdf", pdf, "application/pdf")})
                    paper_id = upload.json()["id"]
                    paper_ids.append(paper_id)

                response = client.post("/api/studies", json={"question": "Compare at pH 7", "paper_ids": paper_ids})
                study = self.wait_study(client, response.json()["id"])
                self.assertEqual(study["status"], "approved")
                references = [client.get(f"/api/papers/{paper_id}/evidence").json()[0]["id"] for paper_id in paper_ids]
                comparison = study["result"]["comparison"]["rows"][0]
                self.assertEqual([claim["evidence"][0] for claim in comparison["findings"]], references)

    def test_metadata_only_and_invalid_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            with TestClient(create_app(Settings(Path(folder)), model=TestModel(), router=TestRouter())) as client:
                response = client.post("/api/papers", files={"file": ("invalid.pdf", b"not a PDF", "application/pdf")})
                self.assertEqual(response.status_code, 422)
                response = client.post("/api/studies", json={"question": "Search example", "providers": ["openalex"]})
                study = self.wait_study(client, response.json()["id"])
                self.assertEqual(study["status"], "waiting_parse")
                self.assertEqual(study["result"]["papers"][0]["full_text"], "unavailable")
                self.assertNotIn("report", study["result"])

    def test_all_screened_papers_remain_available_for_user_selection(self):
        class SearchStub:
            async def search(self, provider, query, request):
                return [paper_record(provider, "1", "Australian creative writing"),
                        paper_record(provider, "2", "A reading of Dream of the Red Chamber", doi="10.1234/novel")]

        with tempfile.TemporaryDirectory() as folder:
            app = create_app(Settings(Path(folder)), model=RelevanceModel(), router=SearchStub())
            with TestClient(app) as client:
                response = client.post("/api/studies", json={"question": "Find Chinese classical novels", "providers": ["openalex", "doaj"]})
                study = self.wait_study(client, response.json()["id"])
                self.assertEqual(study["status"], "waiting_parse")
                self.assertEqual([(row["count"], row["relevant_count"]) for row in study["result"]["coverage"]], [(2, 1), (2, 1)])
                self.assertEqual([paper["title"] for paper in study["result"]["papers"]], ["A reading of Dream of the Red Chamber", "Australian creative writing"])
                self.assertEqual({source["provider"] for source in study["result"]["papers"][0]["sources"]}, {"openalex", "doaj"})
                self.assertEqual(len(client.get("/api/papers").json()), 2)

    def test_remote_connection_is_redacted_and_requires_task_consent(self):
        def fake_deepseek(request):
            self.assertEqual(str(request.url), "https://api.deepseek.com/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer unit-test-key")
            self.assertIn(b"deepseek-flash", request.content)
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})

        transport = httpx.MockTransport(fake_deepseek)
        client_class = httpx.AsyncClient
        with tempfile.TemporaryDirectory() as folder, TestClient(create_app(Settings(Path(folder)))) as client:
            data = {"question": "Find Chinese classical novels", "providers": ["openalex"]}
            self.assertEqual(client.post("/api/studies", json=data).status_code, 409)
            response = client.put("/api/connections/model", json={"provider": "deepseek", "api_key": "unit-test-key"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("unit-test-key", response.text)
            self.assertNotIn("unit-test-key", client.get("/api/health").text)
            self.assertEqual(response.json()["model_host"], "api.deepseek.com")
            self.assertEqual(client.post("/api/studies", json={**data, "connection_version": response.json()["connection_version"]}).status_code, 409)
            self.assertEqual(client.post("/api/studies", json={**data, "external_consent": True, "connection_version": 0}).status_code, 409)
            with patch("researchpilot.model.httpx.AsyncClient", side_effect=lambda **kwargs: client_class(transport=transport, **kwargs)):
                self.assertEqual(client.post("/api/connections/model/test").json(), {"ok": True})

    def test_empty_analysis_or_report_cannot_pass_review(self):
        for empty_type, phase in [(Analysis, "paper"), (Report, "final")]:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                app = create_app(Settings(Path(folder)), model=EmptyOutputModel(empty_type))
                with TestClient(app) as client:
                    upload = client.post("/api/papers", files={"file": ("sample.pdf", sample_pdf("G1 pH 7: Removal 50%"), "application/pdf")})
                    response = client.post("/api/studies", json={"question": "Check the pH 7 result.", "paper_ids": [upload.json()["id"]]})
                    study = self.wait_study(client, response.json()["id"])
                    self.assertEqual(study["status"], "waiting_review" if phase == "paper" else "review_failed")
                    attempts = [item for item in study["result"]["audit_log"] if item["phase"] == phase]
                    self.assertEqual(len(attempts), 3)
                    self.assertTrue(all(not attempt["approved"] and attempt["issues"] for attempt in attempts))

    def test_recover_preserves_existing_artifacts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            store = Store(path)
            study_id = store.create_study(StudyRequest(question="Check data"))
            store.update_study(study_id, status="running", plan={"queries": ["paper"]})
            with TestClient(create_app(Settings(path))) as client:
                study = client.get(f"/api/studies/{study_id}").json()
                self.assertEqual(study["status"], "interrupted")
                self.assertEqual(study["result"]["plan"], {"queries": ["paper"]})

    def test_explicit_retry_after_three_reviews_restarts_failed_paper_only(self):
        class RetryModel(TestModel):
            ready=False
            counts={}
            async def ask(self,role,instruction,payload,response_type):
                if role=='Paper Analysis':
                    title=payload['paper']['title']; self.counts[title]=self.counts.get(title,0)+1
                if role=='Reviewer（单篇）' and not self.ready:
                    return Audit(approved=False,issues=[{'reason':'Injected review failure','target':'paper_analysis'}])
                return await super().ask(role,instruction,payload,response_type)
        with tempfile.TemporaryDirectory() as folder:
            model=RetryModel()
            with TestClient(create_app(Settings(Path(folder)),model=model)) as client:
                pid=client.post('/api/papers',files={'file':('retry.pdf',sample_pdf('G1 pH 7 Removal 50%'),'application/pdf')}).json()['id']
                sid=client.post('/api/studies',json={'question':'Check review recovery','paper_ids':[pid]}).json()['id']
                failed=self.wait_study(client,sid)
                self.assertEqual(failed['status'],'waiting_review')
                original_log=list(failed['result']['audit_log'])
                self.assertEqual(len(original_log),3)
                count=model.counts['retry']
                model.ready=True
                self.assertEqual(client.post(f'/api/studies/{sid}/retry-papers').status_code,202)
                recovered=self.wait_study(client,sid)
                self.assertEqual(recovered['status'],'approved')
                self.assertGreater(model.counts['retry'],count)
                self.assertEqual(recovered['result']['audit_log'][:3],original_log)
                self.assertEqual(len(recovered['result']['checkpoint_history']),1)

    def test_saved_draft_versions_never_replace_approved_report(self):
        with tempfile.TemporaryDirectory() as folder:
            with TestClient(create_app(Settings(Path(folder)),model=TestModel())) as client:
                pid=client.post('/api/papers',files={'file':('a.pdf',sample_pdf('G1 pH 7 Removal 50%'),'application/pdf')}).json()['id']
                sid=client.post('/api/studies',json={'question':'Check drafts','paper_ids':[pid]}).json()['id']
                approved=self.wait_study(client,sid)
                path=f'/api/studies/{sid}/report-versions'
                one=client.post(path,json={'content':'Version one: user draft.'}).json()
                client.post(path,json={'content':'Version two: edited.'})
                restored=client.post(path,json={'content':one['content']}).json()
                self.assertNotEqual(restored['id'],one['id'])
                self.assertEqual(len(client.get(path).json()),3)
                current=client.get(f'/api/studies/{sid}').json()
                self.assertEqual(current['status'],'approved')
                self.assertEqual(current['result']['report'],approved['result']['report'])
                self.assertEqual(restored['status'],'user_draft')

    def test_retry_final_only_preserves_papers_comparison_and_audit_history(self):
        class FinalRetryModel(ComparisonModel):
            blocked=True
            async def ask(self,role,instruction,payload,response_type):
                if role=='Reviewer（综合）' and self.blocked:
                    self.calls.append(role)
                    return Audit(approved=False,issues=[{'reason':'Revise wording','target':'synthesis'}])
                return await super().ask(role,instruction,payload,response_type)
        with tempfile.TemporaryDirectory() as folder:
            model=FinalRetryModel()
            with TestClient(create_app(Settings(Path(folder)),model=model)) as client:
                ids=[]
                for n in (1,2):
                    ids.append(client.post('/api/papers',files={'file':(f'{n}.pdf',sample_pdf(f'G{n} pH 7 Removal 50%'),'application/pdf')}).json()['id'])
                sid=client.post('/api/studies',json={'question':'Compare pH 7 results','paper_ids':ids}).json()['id']
                failed=self.wait_study(client,sid); self.assertEqual(failed['status'],'review_failed')
                result=failed['result'];self.assertEqual(len([a for a in result['audit_log'] if a['phase']=='final']),3)
                paper_calls=model.calls.count('Paper Analysis'); comparison_calls=model.calls.count('Comparison')
                model.blocked=False
                self.assertEqual(client.post(f'/api/studies/{sid}/retry-report').status_code,202)
                self.assertEqual(client.post(f'/api/studies/{sid}/retry-report').status_code,409)
                approved=self.wait_study(client,sid);self.assertEqual(approved['status'],'approved')
                new=approved['result'];self.assertEqual(new['paper_analyses'],result['paper_analyses']);self.assertEqual(new['comparison'],result['comparison'])
                self.assertEqual(model.calls.count('Paper Analysis'),paper_calls);self.assertEqual(model.calls.count('Comparison'),comparison_calls)
                self.assertEqual(new['audit_log'][:-1],result['audit_log']);self.assertEqual(new['audit_log'][-1]['cycle'],1)
                self.assertEqual(new['report_checkpoint_history'][0]['report'],result['report'])
                self.assertEqual(client.post(f'/api/studies/{sid}/retry-report').status_code,409)

    def test_cancel_and_resume_synthesis_reuses_approved_single_analysis(self):
        import asyncio
        class InterruptModel(TestModel):
            block=True
            started=False
            async def ask(self,role,instruction,payload,response_type):
                if role=='Synthesis' and self.block:
                    self.started=True
                    await asyncio.sleep(60)
                return await super().ask(role,instruction,payload,response_type)
        with tempfile.TemporaryDirectory() as folder:
            model=InterruptModel()
            with TestClient(create_app(Settings(Path(folder)),model=model)) as client:
                pid=client.post('/api/papers',files={'file':('a.pdf',sample_pdf('G1 pH 7 Removal 50%'),'application/pdf')}).json()['id']
                sid=client.post('/api/studies',json={'question':'Check interrupted synthesis','paper_ids':[pid]}).json()['id']
                for _ in range(150):
                    state=client.get(f'/api/studies/{sid}').json()
                    actions={'waiting_plan':('confirm-plan',None),'waiting_papers':('confirm-papers',{'paper_ids':[pid]}),'waiting_parse':('confirm-parse',{'paper_ids':[pid]})}
                    if state['status'] in actions:
                        action,body=actions[state['status']]
                        client.post(f'/api/studies/{sid}/{action}',json=body)
                    if model.started: break
                    time.sleep(.02)
                self.assertTrue(model.started)
                count=model.calls.count('Paper Analysis')
                self.assertEqual(client.post(f'/api/studies/{sid}/cancel').status_code,200)
                for _ in range(100):
                    if client.get(f'/api/studies/{sid}').json()['status']=='cancelled': break
                    time.sleep(.02)
                model.block=False
                self.assertEqual(client.post(f'/api/studies/{sid}/resume').status_code,202)
                resumed=self.wait_study(client,sid)
                self.assertEqual(resumed['status'],'approved')
                self.assertEqual(model.calls.count('Paper Analysis'),count)
                self.assertTrue(resumed['result']['paper_analyses'][0]['approved'])

    def test_duplicate_doi_keeps_provenance(self):
        papers = merge_papers([
            paper_record("openalex", "W1", "A research study", doi="https://doi.org/10.1234/EXAMPLE"),
            paper_record("sciencedirect", "P1", "A research study", doi="10.1234/example", abstract="Evidence."),
        ])
        self.assertEqual(len(papers), 1)
        self.assertEqual({source.provider for source in papers[0].sources}, {"openalex", "sciencedirect"})
        self.assertEqual(papers[0].abstract, "Evidence.")


class ExperimentMergeTest(unittest.TestCase):
    def test_redundant_metric_condition_is_deduplicated_and_evidence_merged(self):
        from researchpilot.schema import Experiment
        from researchpilot.workflow import merge_experiments
        common={'group':'M','metric':'预测耗时','value':'3.8','unit':'s'}
        one=Experiment(**common,conditions={'噪声':'60 dB'},evidence=['e1'])
        duplicate=Experiment(**common,conditions={'评价指标':'预测耗时','噪声':'60 dB'},evidence=['e2'])
        independent=Experiment(**common,conditions={'噪声':'50 dB'},evidence=['e3'])
        repeat=Experiment(**common,conditions={'噪声':'60 dB','重复编号':'2'},evidence=['e4'])
        result=merge_experiments([one,duplicate,independent,repeat])
        self.assertEqual(len(result),3)
        self.assertEqual(result[0].evidence,['e1','e2'])
        self.assertEqual(result[0].conditions,{'噪声':'60 dB'})
        self.assertIn('评价指标',duplicate.conditions)
