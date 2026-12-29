from dataclasses import dataclass
from os import getenv
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


MODEL_PRESETS = {
    "deepseek": ("https://api.deepseek.com", "deepseek-flash"),
    "openai": ("https://api.openai.com/v1", "gpt-4.1-mini"),
}


def connection_url(value: str, *, local_mcp: bool = False) -> str:
    value = value.strip().rstrip("/")
    parsed = urlsplit(value)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("请输入不含账号、密钥或查询参数的服务地址。")
    if parsed.scheme != "https" and not (local_mcp and loopback and parsed.scheme == "http"):
        raise ValueError("外部服务地址须使用 HTTPS。本机 MCP 可使用回环 HTTP 地址。")
    if loopback and not local_mcp:
        raise ValueError("请填写外部模型服务地址。")
    return value


@dataclass(frozen=True)
class Settings:
    data: Path
    model_url: str = ""
    model: str = ""
    api_key: str = ""
    embedding_url: str = ""
    embedding_model: str = ""
    embedding_key: str = ""
    openalex_key: str = ""
    elsevier_key: str = ""
    mcp_url: str = ""
    mcp_tool: str = ""
    mcp_source: str = "cnki"
    mcp_token: str = ""

    @classmethod
    def from_env(cls):
        load_dotenv()
        def setting(name: str, default: str = "") -> str:
            return getenv(f"RESEARCHPILOT_{name}", default).strip()
        return cls(Path(setting("DATA", "data")), setting("MODEL_URL"), setting("MODEL"), setting("API_KEY"),
                   setting("EMBEDDING_URL"), setting("EMBEDDING_MODEL"), setting("EMBEDDING_KEY"),
                   setting("OPENALEX_KEY"), setting("ELSEVIER_KEY"), setting("MCP_URL"), setting("MCP_TOOL"),
                   setting("MCP_SOURCE", "cnki"), setting("MCP_TOKEN"))
