import asyncio
import json
import os
from contextlib import asynccontextmanager
from collections.abc import Awaitable, Callable
from typing import Any
from pathlib import Path
from typing import Literal
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client
from pydantic import BaseModel, Field, SecretStr, model_validator

from .schema import now
from .settings import connection_url
from .storage import Store


def browser_mode(server: dict) -> str:
    config = server["config"]
    return "extension" if "--extension" in config.get("args", []) else "standalone"


BROWSER_PROBE = """async (page) => {
  const providers = [...new Set(page.context().pages().map(p => {
    try { const h = new URL(p.url()).hostname;
      if (h === "cnki.net" || h.endsWith(".cnki.net")) return "cnki";
      if (h === "sciencedirect.com" || h.endsWith(".sciencedirect.com")) return "sciencedirect";
    } catch {}
    return null;
  }).filter(Boolean))];
  return {providers};
}"""


class MCPConnection(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    purpose: Literal["generic", "paper", "browser"] = "generic"
    browser_mode: Literal["extension", "standalone"] | None = None
    chrome_download_dir: str = ""
    paper_sources: str = Field(default="europepmc,openalex", min_length=1, max_length=500)
    transport: Literal["stdio", "http"] = "stdio"
    command: str = ""
    args: list[str] = Field(default_factory=list, max_length=64)
    cwd: str = ""
    url: str = ""
    enabled: bool = True
    keep_alive: bool = False
    timeout_seconds: int = Field(default=90, ge=10, le=600)
    auth_header: Literal["Authorization", "X-MCP-Key"] = "Authorization"
    token: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def validate_connection(self):
        if self.purpose == "browser":
            self.browser_mode = self.browser_mode or ("standalone" if "--user-data-dir" in self.args else "extension")
            if self.browser_mode == "extension":
                if self.chrome_download_dir and (not Path(self.chrome_download_dir).is_absolute() or not Path(self.chrome_download_dir).is_dir()):
                    raise ValueError("Chrome 下载位置必须为已存在的绝对目录。")
                if self.transport != "stdio" or "--extension" not in self.args or not self.keep_alive:
                    raise ValueError("Chrome 扩展模式需要 stdio、--extension 和保持连接。")
                banned = {"--user-data-dir", "--executable-path", "--cdp-endpoint", "--resume-session",
                          "--close-tabs-on-disconnect", "--headless", "--isolated", "--storage-state", "--config"}
                if any(arg.split("=", 1)[0] in banned for arg in self.args):
                    raise ValueError("Chrome 扩展模式不得接管独立配置、自动授权或关闭用户标签页。")
            elif "--extension" in self.args:
                raise ValueError("独立浏览器配置不得包含 --extension。")
        if self.transport == "stdio":
            if not self.command.strip():
                raise ValueError("请填写 MCP 启动程序。")
            if self.cwd and (not Path(self.cwd).is_absolute() or not Path(self.cwd).is_dir()):
                raise ValueError("工作目录必须是已存在的绝对路径。")
        else:
            self.url = connection_url(self.url, local_mcp=True)
        return self


class MCPGateway:
    def __init__(self, store: Store):
        self.store = store
        self.tokens: dict[str, str] = {}
        self.workers: dict[str, asyncio.Task] = {}
        self.queues: dict[str, asyncio.Queue] = {}
        self.browser_authorizations: dict[str, dict] = {}

    def servers(self) -> list[dict]:
        with self.store.connect() as db:
            rows = db.execute("SELECT payload FROM mcp_servers ORDER BY rowid").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def enabled_server(self, purpose: str) -> dict:
        candidates = [server for server in self.servers()
                      if server["config"].get("purpose") == purpose and server["config"]["enabled"]]
        if purpose == "browser":
            # Never silently fall back to the old Chromium profile.
            candidates = ([server for server in candidates if browser_mode(server) == "extension"] or
                          [server for server in candidates if server["config"].get("browser_mode") == "standalone"])
        server = next(iter(candidates), None)
        if server is None:
            raise ValueError("请在 MCP 管理中添加并启用相应用途的服务。")
        return server

    def server(self, server_id: str) -> dict:
        with self.store.connect() as db:
            row = db.execute("SELECT payload FROM mcp_servers WHERE id=?", (server_id,)).fetchone()
        if row is None:
            raise KeyError(server_id)
        return json.loads(row["payload"])

    def persist(self, server: dict) -> dict:
        with self.store.connect() as db:
            db.execute("INSERT INTO mcp_servers VALUES (?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                       (server["id"], json.dumps(server, ensure_ascii=False)))
        return server

    def configure(self, connection: MCPConnection, server_id: str | None = None) -> dict:
        server_id = server_id or uuid4().hex[:16]
        config = connection.model_dump(exclude={"token"})
        token = connection.token.get_secret_value().strip()
        if token:
            self.tokens[server_id] = token
        return self.persist({"id": server_id, "config": config, "tools": [], "status": "untested",
                             "last_error": "", "calls": [], "auth_required": bool(token or self.tokens.get(server_id))})

    @asynccontextmanager
    async def session(self, server: dict):
        config = server["config"]
        if not config["enabled"]:
            raise ValueError("请先启用 MCP 服务。")
        token = self.tokens.get(server["id"], "")
        if server.get("auth_required") and not token:
            raise ValueError("服务重启后需要重新填写此 MCP 的访问令牌。")
        if config["transport"] == "stdio":
            env = None
            if config.get("purpose") == "browser" and browser_mode(server) == "extension":
                env = {"PLAYWRIGHT_MCP_EXTENSION_TOKEN": "", "PLAYWRIGHT_MCP_RESUME_SESSION": "0",
                       "PLAYWRIGHT_MCP_CLOSE_TABS_ON_DISCONNECT": "0"}
            params = StdioServerParameters(command=config["command"], args=config["args"], cwd=config["cwd"] or None, env=env)
            with open(os.devnull, "w") as errors:
                async with stdio_client(params, errlog=errors) as (read, write):
                    async with ClientSession(read, write) as session:
                        await asyncio.wait_for(session.initialize(), timeout=30)
                        yield session
        else:
            value = f"Bearer {token}" if config["auth_header"] == "Authorization" else token
            headers = {config["auth_header"]: value} if token else None
            async with streamablehttp_client(config["url"], headers=headers) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), timeout=30)
                    yield session

    def record(self, server_id: str, action: str, ok: bool, **changes) -> dict:
        server = self.server(server_id)
        calls = server.get("calls", []) + [{"at": now(), "action": action, "ok": ok}]
        server.update(changes, calls=calls[-50:])
        return self.persist(server)

    async def execute(self, server: dict, action: Callable[[ClientSession], Awaitable[Any]]):
        if not server["config"]["enabled"]:
            raise ValueError("请先启用 MCP 服务。")
        timeout = server["config"].get("timeout_seconds", 90)
        if not server["config"].get("keep_alive"):
            async with asyncio.timeout(timeout), self.session(server) as session:
                return await action(session)
        server_id = server["id"]
        if server_id not in self.workers:
            queue = asyncio.Queue()
            self.queues[server_id] = queue
            self.workers[server_id] = asyncio.create_task(self.serve(server, queue))
        future = asyncio.get_running_loop().create_future()
        self.queues[server_id].put_nowait((action, future))
        return await asyncio.wait_for(future, timeout=timeout + 35)

    async def serve(self, server: dict, queue: asyncio.Queue):
        pending = None
        try:
            async with self.session(server) as session:
                while True:
                    action, pending = await queue.get()
                    if pending.cancelled():
                        continue
                    try:
                        async with asyncio.timeout(server["config"].get("timeout_seconds", 90)):
                            result = await action(session)
                        if not pending.done():
                            pending.set_result(result)
                    except Exception:
                        if not pending.done():
                            pending.set_exception(ValueError("MCP 工具调用失败。"))
                    pending = None
        except Exception:
            pass
        finally:
            if pending is not None and not pending.done():
                pending.set_exception(ValueError("MCP 会话已断开，请重新连接。"))
            while not queue.empty():
                _, future = queue.get_nowait()
                if not future.done():
                    future.set_exception(ValueError("MCP 会话已断开，请重新连接。"))
            self.workers.pop(server["id"], None)
            self.queues.pop(server["id"], None)

    async def close(self, server_id: str | None = None):
        for key in list(self.browser_authorizations):
            if server_id is None or key == server_id:
                self.browser_authorizations.pop(key, None)
        tasks = [task for key, task in self.workers.items() if server_id is None or key == server_id]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def discover(self, server_id: str) -> dict:
        server = self.server(server_id)
        previous = {tool["name"]: tool["enabled"] for tool in server["tools"]}

        async def list_tools(session):
            tools = []
            cursor = None
            while True:
                result = await session.list_tools(cursor=cursor)
                tools.extend({"name": tool.name, "description": tool.description or "",
                              "input_schema": tool.inputSchema, "enabled": previous.get(tool.name, False)}
                             for tool in result.tools)
                cursor = result.nextCursor
                if not cursor:
                    return tools
        try:
            tools = await self.execute(server, list_tools)
            return self.record(server_id, "发现工具", True, tools=tools, status="connected", last_error="")
        except Exception as error:
            message = "MCP 连接失败，请核对启动程序、工作目录、服务地址及授权。"
            self.record(server_id, "发现工具", False, status="error", last_error=message)
            raise ValueError(message) from error

    def toggle_tool(self, server_id: str, tool_name: str, enabled: bool) -> dict:
        server = self.server(server_id)
        tool = next((tool for tool in server["tools"] if tool["name"] == tool_name), None)
        if tool is None:
            raise KeyError(tool_name)
        tool["enabled"] = enabled
        return self.persist(server)

    def browser_status(self, server_id: str) -> dict:
        server = self.server(server_id)
        if server["config"].get("purpose") != "browser":
            raise ValueError("不是 Browser MCP。")
        mode = browser_mode(server)
        status = self.browser_authorizations.get(server_id, {})
        if server_id not in self.workers and status.get("state") == "authorized":
            status = {}
        return {"mode": mode, "state": status.get("state", "disconnected"),
                "providers": status.get("providers", []), "checked_at": status.get("checked_at"),
                "message": status.get("message", "等待手动连接与标签页授权。")}

    async def connect_browser(self, server_id: str) -> dict:
        server = self.server(server_id)
        if server["config"].get("purpose") != "browser" or browser_mode(server) != "extension":
            raise ValueError("请选择 Chrome 官方扩展模式。")
        if not server["config"]["enabled"]:
            raise ValueError("请先启用服务。")
        if self.browser_status(server_id)["state"] == "connecting":
            raise ValueError("正在等待 Chrome 授权，请勿重复发起。")
        self.browser_authorizations[server_id] = {"state": "connecting", "message": "请在 Chrome 官方授权页选择知网或 ScienceDirect 标签页。"}
        try:
            if not server["tools"]:
                server = await self.discover(server_id)
            name = next((t["name"] for t in server["tools"] if t["name"] in {"browser_run_code", "browser_run_code_unsafe"}), None)
            if not name:
                raise ValueError("当前版本没有受控 Playwright 执行工具。")
            result = await self.execute(server, lambda session: session.call_tool(name, {"code": BROWSER_PROBE}))
            if result.isError:
                raise ValueError("Chrome 扩展未连接或授权未完成。")
            from .sources import mcp_content
            data = mcp_content(result)
            if isinstance(data, str):
                data = data.split("### Result\n", 1)[-1].split("\n### ", 1)[0].strip()
                if data.startswith("```"):
                    data = data.split("\n", 1)[-1].rsplit("```", 1)[0]
                data = json.loads(data)
            providers = sorted(set(data.get("providers", [])) & {"cnki", "sciencedirect"}) if isinstance(data, dict) else []
            if not providers:
                await self.close(server_id)
                raise ValueError("未授权知网或 ScienceDirect 标签页，请重新连接并选择。")
            self.toggle_tool(server_id, name, True)
            self.browser_authorizations[server_id] = {"state": "authorized", "providers": providers,
                "checked_at": now(), "message": "已确认扩展授权；只使用所选学术标签页。"}
            self.record(server_id, "Chrome 标签页授权检查", True)
        except Exception as error:
            await self.close(server_id)
            self.browser_authorizations[server_id] = {"state": "disconnected", "checked_at": now(),
                "message": "未连接或授权未通过，请确认安装官方扩展并选择学术标签页。"}
            self.record(server_id, "Chrome 标签页授权检查", False)
            raise ValueError(self.browser_authorizations[server_id]["message"]) from error
        return self.browser_status(server_id)

    def require_browser_authorization(self, server: dict, provider: str | None = None) -> None:
        if server["config"].get("purpose") != "browser" or browser_mode(server) != "extension":
            return
        status = self.browser_status(server["id"])
        provider = "sciencedirect" if provider == "sciencedirect_browser" else provider
        if status["state"] != "authorized" or (provider and provider not in status["providers"]):
            raise ValueError("Chrome 尚未授权所需学术标签页，请先连接和手动授权。")

    async def call(self, server_id: str, tool_name: str, arguments: dict):
        server = self.server(server_id)
        self.require_browser_authorization(server)
        if not any(tool["name"] == tool_name and tool["enabled"] for tool in server["tools"]):
            raise ValueError("MCP 工具未启用。")
        try:
            result = await self.execute(server, lambda session: session.call_tool(tool_name, arguments))
            if result.isError:
                raise ValueError("MCP 工具执行失败。")
            self.record(server_id, tool_name, True)
            return result
        except Exception as error:
            if server["config"].get("purpose") == "browser" and browser_mode(server) == "extension":
                self.browser_authorizations.pop(server_id, None)
            self.record(server_id, tool_name, False)
            raise ValueError("MCP 工具执行失败，请查看服务状态后重试。") from error
