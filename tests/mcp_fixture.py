"""Local protocol fixture, with no external academic service or model calls."""
from mcp.server.fastmcp import FastMCP
import os

server = FastMCP("ResearchPilot protocol fixture")


@server.tool()
def echo_query(query: str) -> dict:
    """Return the input for verifying the client transport."""
    return {"query": query}


@server.tool()
def session_identity() -> dict:
    """Return this fixture process identity to verify connection lifetime."""
    return {"pid": os.getpid()}


if __name__ == "__main__":
    server.run(transport="stdio")
