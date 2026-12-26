from dataclasses import dataclass
from os import getenv
from pathlib import Path

from dotenv import load_dotenv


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

    @classmethod
    def from_env(cls):
        load_dotenv()
        def setting(name: str, default: str = "") -> str:
            return getenv(f"RESEARCHPILOT_{name}", default).strip()
        return cls(Path(setting("DATA", "data")), setting("MODEL_URL"), setting("MODEL"), setting("API_KEY"),
                   setting("EMBEDDING_URL"), setting("EMBEDDING_MODEL"), setting("EMBEDDING_KEY"),
                   setting("OPENALEX_KEY"), setting("ELSEVIER_KEY"), setting("MCP_URL"), setting("MCP_TOOL"),
                   setting("MCP_SOURCE", "cnki"))
