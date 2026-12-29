import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from researchpilot.app import create_app
from researchpilot.mcp_gateway import MCPGateway
from researchpilot.settings import Settings
from researchpilot.storage import Store


class MCPGatewayTest(unittest.TestCase):
    def test_stdio_discovery_tool_controls_and_configuration_survive_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(Path(directory))
            with TestClient(create_app(settings)) as client:
                response = client.post("/api/mcp/servers", json={
                    "name": "Protocol fixture", "command": sys.executable,
                    "args": [str(Path(__file__).with_name("mcp_fixture.py"))],
                })
                self.assertEqual(response.status_code, 201)
                server_id = response.json()["id"]
                response = client.post(f"/api/mcp/servers/{server_id}/discover")
                self.assertEqual(response.status_code, 200, response.text)
                tools = response.json()["tools"]
                self.assertEqual({tool["name"]: tool["enabled"] for tool in tools}, {"echo_query": False, "session_identity": False})
                gateway = MCPGateway(Store(settings.data))
                with self.assertRaises(ValueError):
                    asyncio.run(gateway.call(server_id, "echo_query", {"query": "blocked"}))
                self.assertEqual(client.patch(f"/api/mcp/servers/{server_id}/tools", json={
                    "name": "echo_query", "enabled": True,
                }).status_code, 200)
                result = asyncio.run(gateway.call(server_id, "echo_query", {"query": "traceable"}))
                content = result.structuredContent or json.loads(next(item.text for item in result.content if item.type == "text"))
                self.assertEqual(content, {"query": "traceable"})
                self.assertTrue(client.post(f"/api/mcp/servers/{server_id}/discover").json()["tools"][0]["enabled"])
            with TestClient(create_app(settings)) as client:
                server = client.get("/api/mcp/servers").json()[0]
                self.assertEqual(server["id"], server_id)
                self.assertTrue(server["tools"][0]["enabled"])
                self.assertTrue(any(call["action"] == "echo_query" for call in server["calls"]))
                self.assertEqual(client.patch(f"/api/mcp/servers/{server_id}", json={"enabled": False}).status_code, 200)
                self.assertEqual(client.post(f"/api/mcp/servers/{server_id}/discover").status_code, 502)

    def test_persistent_session_reuses_process_and_reconnects_after_close(self):
        async def scenario(folder):
            from researchpilot.mcp_gateway import MCPConnection
            gateway = MCPGateway(Store(Path(folder)))
            server = gateway.configure(MCPConnection(name="Persistent fixture", command=sys.executable,
                args=[str(Path(__file__).with_name("mcp_fixture.py"))], keep_alive=True))
            try:
                await gateway.discover(server["id"])
                gateway.toggle_tool(server["id"], "session_identity", True)
                first = await gateway.call(server["id"], "session_identity", {})
                second = await gateway.call(server["id"], "session_identity", {})
                self.assertEqual(first.content, second.content)
                await gateway.close(server["id"])
                third = await gateway.call(server["id"], "session_identity", {})
                self.assertNotEqual(first.content, third.content)
            finally:
                await gateway.close()
        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(scenario(folder))

    def test_paper_adapter_normalizes_metadata_and_retains_verified_pdf(self):
        from types import SimpleNamespace
        import pymupdf
        from researchpilot.schema import StudyRequest
        from researchpilot.sources import ToolRouter

        class GatewayStub:
            def enabled_server(self, purpose):
                return {"id": "fixture", "config": {"paper_sources": "arxiv"}}

            async def call(self, server_id, tool, arguments):
                if tool == "search_papers":
                    self.sources = arguments["sources"]
                    data = {"papers": [{"paper_id": "1234.56789", "title": "Protocol fixture paper",
                            "source": "arxiv", "authors": "Alpha; Beta", "published_date": "2026-01-02",
                            "doi": "10.1234/fixture"}]}
                    return SimpleNamespace(structuredContent=None, content=[SimpleNamespace(type="text", text=json.dumps(data))])
                if arguments["use_scihub"]:
                    raise AssertionError("Only open-source acquisition was authorized")
                path = Path(arguments["save_path"]) / "fixture.pdf"
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((60, 75), "Protocol fixture text")
                    path.write_bytes(pdf.tobytes())
                return SimpleNamespace(structuredContent={"result": str(path)}, content=[])

        async def scenario(folder):
            store = Store(Path(folder))
            stub = GatewayStub()
            router = ToolRouter(Settings(Path(folder)), stub)
            papers = await router.search("paper_mcp", "fixture", StudyRequest(question="fixture"))
            self.assertEqual(stub.sources, "arxiv")
            self.assertEqual(papers[0].authors, ["Alpha", "Beta"])
            self.assertEqual(papers[0].year, 2026)
            self.assertEqual(papers[0].sources[0].mcp_server_id, "fixture")
            saved = await router.acquire_via_mcp(store, papers[0])
            self.assertEqual(saved.full_text, "available")
            self.assertEqual(store.fragments([saved.id]), [])
            self.assertTrue((store.files / f"{saved.id}.pdf").read_bytes().startswith(b"%PDF-"))
        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(scenario(folder))

    def test_mcp_token_is_not_returned_or_stored(self):
        with tempfile.TemporaryDirectory() as directory:
            with TestClient(create_app(Settings(Path(directory)))) as client:
                response = client.post("/api/mcp/servers", json={
                    "name": "Authorized service", "transport": "http", "url": "http://127.0.0.1:8765/mcp",
                    "auth_header": "X-MCP-Key", "token": "test-private-credential",
                })
                self.assertEqual(response.status_code, 201)
                self.assertNotIn("test-private-credential", response.text)
                self.assertNotIn("test-private-credential", client.get("/api/mcp/servers").text)
            self.assertNotIn(b"test-private-credential", (Path(directory) / "researchpilot.sqlite").read_bytes())


class BrowserExtensionTest(unittest.TestCase):
    def test_explicit_extension_preferred_and_legacy_not_implicitly_launched(self):
        from researchpilot.mcp_gateway import MCPConnection
        from pydantic import ValidationError
        with tempfile.TemporaryDirectory() as folder:
            gateway = MCPGateway(Store(Path(folder)))
            old = gateway.configure(MCPConnection(name="Original", purpose="browser", browser_mode="standalone",
                    command=sys.executable, args=["old", "--user-data-dir", "profile"], keep_alive=True))
            old["config"].pop("browser_mode")  # Pre-migration configuration remains intact.
            gateway.persist(old)
            with self.assertRaises(ValueError):
                gateway.enabled_server("browser")
            new = gateway.configure(MCPConnection(name="Chrome", purpose="browser", command=sys.executable,
                    args=["cli", "--extension"], keep_alive=True))
            self.assertEqual(gateway.enabled_server("browser")["id"], new["id"])
            self.assertEqual(gateway.server(old["id"]), old)
            self.assertEqual(gateway.browser_status(new["id"])["state"], "disconnected")
            with self.assertRaises(ValueError):
                gateway.require_browser_authorization(new, "cnki")
            for flag in ("--resume-session", "--close-tabs-on-disconnect", "--user-data-dir", "--cdp-endpoint"):
                with self.assertRaises(ValidationError):
                    MCPConnection(name="Unsafe", purpose="browser", browser_mode="extension", command=sys.executable,
                                  args=["cli", "--extension", flag], keep_alive=True)

    def test_authorization_is_in_memory_provider_scoped_and_revoked(self):
        from types import SimpleNamespace
        from researchpilot.mcp_gateway import MCPConnection
        class StubGateway(MCPGateway):
            async def execute(self, server, action):
                if server["id"] not in self.workers:
                    self.workers[server["id"]] = asyncio.create_task(asyncio.sleep(600))
                return SimpleNamespace(isError=False, structuredContent={"providers":["cnki"]}, content=[])
        async def scenario(folder):
            gateway = StubGateway(Store(Path(folder)))
            server = gateway.configure(MCPConnection(name="Chrome", purpose="browser", command=sys.executable,
                        args=["cli", "--extension"], keep_alive=True))
            server["tools"] = [{"name":"browser_run_code_unsafe","enabled":False}]
            gateway.persist(server)
            with self.assertRaises(ValueError):
                await gateway.call(server["id"], "browser_run_code_unsafe", {"code":"blocked"})
            try:
                status = await gateway.connect_browser(server["id"])
                self.assertEqual(status["state"], "authorized")
                self.assertEqual(status["providers"], ["cnki"])
                gateway.require_browser_authorization(server, "cnki")
                with self.assertRaises(ValueError):
                    gateway.require_browser_authorization(server, "sciencedirect_browser")
                self.assertEqual(MCPGateway(gateway.store).browser_status(server["id"])["state"], "disconnected")
            finally:
                await gateway.close(server["id"])
            self.assertEqual(gateway.browser_status(server["id"])["state"], "disconnected")
        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(scenario(folder))

    def test_extension_configuration_endpoint_keeps_legacy_server(self):
        with tempfile.TemporaryDirectory() as directory:
            with TestClient(create_app(Settings(Path(directory)))) as client:
                original = client.post("/api/mcp/servers", json={"name":"Original", "purpose":"browser",
                    "browser_mode":"standalone", "command":sys.executable, "args":["cli.js","--user-data-dir","profile"], "keep_alive":True}).json()
                response = client.post(f"/api/mcp/servers/{original['id']}/browser-use-extension")
                self.assertEqual(response.status_code, 201, response.text)
                extension = response.json()
                self.assertIn("--extension", extension["config"]["args"])
                self.assertNotIn("--user-data-dir", extension["config"]["args"])
                self.assertIn(original, client.get("/api/mcp/servers").json())
                self.assertEqual(client.get(f"/api/mcp/servers/{extension['id']}/browser-status").json()["state"], "disconnected")
                self.assertEqual(client.post(f"/api/mcp/servers/{extension['id']}/browser-login", json={"provider":"cnki"}).status_code, 409)
                self.assertEqual(client.post(f"/api/mcp/servers/{extension['id']}/browser-disconnect").status_code, 200)
