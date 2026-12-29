import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import pymupdf
from fastapi.testclient import TestClient

from researchpilot.app import create_app
from researchpilot.settings import Settings


class VisionAPITest(unittest.TestCase):
    def test_encrypted_configuration_restart_edit_disable_delete_and_usage(self):
        secret = "test-bailian-private-key"
        endpoint = "https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        seen = []

        def fake_api(request):
            self.assertEqual(str(request.url), endpoint + "/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer " + secret)
            body = json.loads(request.content)
            self.assertEqual(body["model"], "qwen3.7-plus")
            mixed = body["messages"][-1]["content"]
            self.assertEqual({item["type"] for item in mixed}, {"image_url", "text"})
            self.assertTrue(mixed[0]["image_url"]["url"].startswith("data:image/png;base64,"))
            seen.append(body)
            return httpx.Response(200, json={"choices": [{"message": {"content": "蓝色"}}],
                                           "usage": {"prompt_tokens": 30, "completion_tokens": 2, "total_tokens": 32}})

        client_class = httpx.AsyncClient
        config = {"provider": "Alibaba Cloud Bailian", "base_url": endpoint + "/chat/completions/",
                  "model": "qwen3.7-plus", "api_key": secret}
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(Path(directory))
            with TestClient(create_app(settings)) as client:
                response = client.post("/api/connections/apis", json=config)
                self.assertEqual(response.status_code, 201, response.text)
                saved = response.json()
                self.assertEqual(saved["base_url"], endpoint)
                connection_id = saved["id"]
                self.assertNotIn(secret, response.text)
                self.assertNotIn(secret, client.get("/api/connections/apis").text)
            self.assertNotIn(secret.encode(), (Path(directory) / "researchpilot.sqlite").read_bytes())
            with TestClient(create_app(settings)) as client:
                self.assertEqual(client.get("/api/connections/apis").json()[0]["id"], connection_id)
                self.assertEqual(client.put(f"/api/connections/apis/{connection_id}", json={**config, "api_key": ""}).status_code, 200)
                with patch("researchpilot.model.httpx.AsyncClient", side_effect=lambda **kwargs: client_class(transport=httpx.MockTransport(fake_api), **kwargs)):
                    self.assertEqual(client.post(f"/api/connections/apis/{connection_id}/test").status_code, 200)
                    records = client.get(f"/api/connections/apis/{connection_id}/calls").json()
                    self.assertEqual(records[0]["usage"]["total_tokens"], 32)
                    self.assertNotIn(secret, json.dumps(records))
                    self.assertEqual(client.patch(f"/api/connections/apis/{connection_id}", json={"enabled": False}).status_code, 200)
                    self.assertEqual(client.post(f"/api/connections/apis/{connection_id}/test").status_code, 502)
                    self.assertEqual(len(seen), 1)
                self.assertEqual(client.delete(f"/api/connections/apis/{connection_id}").status_code, 200)
                self.assertEqual(client.get("/api/connections/apis").json(), [])
                self.assertEqual(client.get(f"/api/connections/apis/{connection_id}/calls").status_code, 404)

    def test_parser_keeps_original_region_separate_from_model_interpretation(self):
        def fake_api(request):
            return httpx.Response(200, json={"choices": [{"message": {"content": "图表趋势上升，数值无法可靠提取。"}}]})
        client_class = httpx.AsyncClient
        with tempfile.TemporaryDirectory() as directory, TestClient(create_app(Settings(Path(directory)))) as client:
            with pymupdf.open() as pdf:
                page = pdf.new_page(width=200, height=200)
                page.draw_line((20, 180), (180, 20))
                content = pdf.tobytes()
            paper = client.post("/api/papers", files={"file": ("figure.pdf", content, "application/pdf")}).json()
            connection = client.post("/api/connections/apis", json={"base_url": "https://example.com/v1", "model": "fixture-vision", "api_key": "fixture-secret"}).json()
            payload = {"page": 1, "bbox": [0, 0, 200, 200], "connection_id": connection["id"]}
            with patch("researchpilot.model.httpx.AsyncClient", side_effect=lambda **kwargs: client_class(transport=httpx.MockTransport(fake_api), **kwargs)):
                response = client.post(f"/api/papers/{paper['id']}/figures/analyze", json=payload)
                self.assertEqual(response.status_code, 201, response.text)
                result = response.json()
                self.assertEqual(result["paper_id"], paper["id"])
                self.assertEqual(result["page"], 1)
                self.assertTrue(result["document_id"])
                self.assertTrue(result["image_id"])
                self.assertTrue(result["evidence_id"].startswith("vision:"))
                self.assertFalse(result["verified"])
                self.assertEqual(result["kind"], "model_interpretation")
                self.assertEqual(client.get(result["image_url"]).headers["content-type"], "image/png")
                self.assertEqual(client.get(f"/api/papers/{paper['id']}/pdf").content, content)
                self.assertEqual(client.get(f"/api/papers/{paper['id']}/evidence").json(), [])
                self.assertEqual(client.post(f"/api/papers/{paper['id']}/figures/analyze", json={**payload, "page": 2}).status_code, 422)

    def test_api_errors_do_not_echo_keys_or_provider_error_bodies(self):
        secret = "fixture-key-never-echo"
        client_class = httpx.AsyncClient
        with tempfile.TemporaryDirectory() as directory, TestClient(create_app(Settings(Path(directory)))) as client:
            connection = client.post("/api/connections/apis", json={"base_url": "https://example.com/v1", "model": "fixture", "api_key": secret}).json()
            with patch("researchpilot.model.httpx.AsyncClient", side_effect=lambda **kwargs: client_class(
                transport=httpx.MockTransport(lambda request: httpx.Response(401, json={"error": {"message": secret}})), **kwargs)):
                response = client.post(f"/api/connections/apis/{connection['id']}/test")
                self.assertEqual(response.status_code, 502)
                self.assertIn("401", response.text)
                self.assertNotIn(secret, response.text)
                self.assertNotIn(secret, client.get("/api/connections/apis").text)
                self.assertNotIn(secret, client.get(f"/api/connections/apis/{connection['id']}/calls").text)
            invalid = client.post("/api/connections/apis", json={"base_url": "invalid", "model": "fixture", "api_key": secret})
            self.assertEqual(invalid.status_code, 422)
            self.assertNotIn(secret, invalid.text)
