import tempfile
import time
import unittest
from pathlib import Path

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
        if response_type is Report and self.empty_type is Report:
            return Report(title="Empty report", scope="", conclusions=[], limitations=[])
        return await super().ask(role, instruction, payload, response_type)


class ComparisonModel(TestModel):
    async def ask(self, role, instruction, payload, response_type):
        if response_type is Comparison:
            findings = [row["analysis"]["claims"][0] for row in payload["analyses"]]
            return Comparison(rows=[{"topic": "pH", "findings": findings, "comparability": "Same pH"}])
        return await super().ask(role, instruction, payload, response_type)


class WorkbenchTest(unittest.TestCase):
    def wait_study(self, client, study_id):
        for _ in range(100):
            study = client.get(f"/api/studies/{study_id}").json()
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
                fragments = client.get(f"/api/papers/{paper_id}/evidence").json()
                self.assertTrue(all(item["paper_id"] == paper_id and "90%" not in item["text"] for item in fragments))
                response = client.post("/api/studies", json={"question": "Compare removal at pH 7", "paper_ids": [paper_id]})
                self.assertEqual(response.status_code, 202)
                study_id = response.json()["id"]
                study = self.wait_study(client, study_id)
                self.assertEqual(study["status"], "approved")
                stream = client.get(f"/api/studies/{study_id}/events").text
                self.assertIn('event: done\ndata: "approved"', stream)
                audit = study["result"]["audit_log"]
                self.assertEqual([(entry["phase"], entry["approved"]) for entry in audit],
                                 [("paper", False), ("paper", True), ("final", False), ("final", True)])
                self.assertEqual(model.calls.count("Comparison"), 1)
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
                    references.append(client.get(f"/api/papers/{paper_id}/evidence").json()[0]["id"])
                response = client.post("/api/studies", json={"question": "Compare at pH 7", "paper_ids": paper_ids})
                study = self.wait_study(client, response.json()["id"])
                self.assertEqual(study["status"], "approved")
                comparison = study["result"]["comparison"]["rows"][0]
                self.assertEqual([claim["evidence"][0] for claim in comparison["findings"]], references)

    def test_metadata_only_and_invalid_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            with TestClient(create_app(Settings(Path(folder)), model=TestModel(), router=TestRouter())) as client:
                response = client.post("/api/papers", files={"file": ("invalid.pdf", b"not a PDF", "application/pdf")})
                self.assertEqual(response.status_code, 422)
                response = client.post("/api/studies", json={"question": "Search example", "providers": ["openalex"]})
                study = self.wait_study(client, response.json()["id"])
                self.assertEqual(study["status"], "needs_full_text")
                self.assertEqual(study["result"]["papers"][0]["full_text"], "unavailable")
                self.assertNotIn("report", study["result"])

    def test_empty_analysis_or_report_cannot_pass_review(self):
        for empty_type, phase in [(Analysis, "paper"), (Report, "final")]:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                app = create_app(Settings(Path(folder)), model=EmptyOutputModel(empty_type))
                with TestClient(app) as client:
                    upload = client.post("/api/papers", files={"file": ("sample.pdf", sample_pdf("G1 pH 7: Removal 50%"), "application/pdf")})
                    response = client.post("/api/studies", json={"question": "Check the pH 7 result.", "paper_ids": [upload.json()["id"]]})
                    study = self.wait_study(client, response.json()["id"])
                    self.assertEqual(study["status"], "review_failed")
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

    def test_duplicate_doi_keeps_provenance(self):
        papers = merge_papers([
            paper_record("openalex", "W1", "A research study", doi="https://doi.org/10.1234/EXAMPLE"),
            paper_record("sciencedirect", "P1", "A research study", doi="10.1234/example", abstract="Evidence."),
        ])
        self.assertEqual(len(papers), 1)
        self.assertEqual({source.provider for source in papers[0].sources}, {"openalex", "sciencedirect"})
        self.assertEqual(papers[0].abstract, "Evidence.")
