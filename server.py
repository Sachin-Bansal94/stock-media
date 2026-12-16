import os
import httpx
from fastmcp import FastMCP
from fastmcp.server.auth import StaticTokenVerifier

UNSPLASH_KEY = os.environ.get("UNSPLASH_ACCESS_KEY", "")
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")

auth = (
    StaticTokenVerifier(
        tokens={MCP_AUTH_TOKEN: {"sub": "claude-web", "client_id": "claude-web"}}
    )
    if MCP_AUTH_TOKEN
    else None
)

mcp = FastMCP("stock-media", auth=auth)


@mcp.tool
async def search_openverse(
    query: str,
    aspect_ratio: str = "wide",
    commercial_only: bool = True,
    page_size: int = 5,
) -> list[dict]:
    """Primary pool: search Openverse images (wide, tall, or square)."""
    params = {
        "q": query,
        "page_size": min(max(1, page_size), 10),
        "aspect_ratio": aspect_ratio,
    }
    if commercial_only:
        params["license_type"] = "commercial,modification"

    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            "https://openverse.org",
            params=params,
        )
        resp.raise_for_status()
        items = resp.json().get("results", [])

    return [
        {
            "source": "openverse",
            "title": item.get("title"),
            "url": item.get("url"),
            "landing_url": item.get("foreign_landing_url"),
            "creator": item.get("creator"),
            "license": f"{item.get('license', '')} {item.get('license_version', '')}".strip(),
            "width": item.get("width"),
            "height": item.get("height"),
        }
        for item in items
    ]


@mcp.tool
async def search_unsplash_manual(
    query: str,
    user_confirmed: bool = False,
    orientation: str = "landscape",
    per_page: int = 3,
) -> list[dict]:
    """Manual fallback only: requires explicit user request (user_confirmed=True)."""
    if not user_confirmed:
        raise ValueError(
            "Unsplash is restricted to manual picks. Ask the user before calling this tool."
        )
    if not UNSPLASH_KEY:
        raise ValueError("UNSPLASH_ACCESS_KEY is not configured.")

    headers = {"Authorization": f"Client-ID {UNSPLASH_KEY}"}
    params = {
        "query": query,
        "orientation": orientation,
        "per_page": min(max(1, per_page), 5),
    }
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            "https://unsplash.com",
            headers=headers,
            params=params,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])

    return [
        {
            "source": "unsplash",
            "url": item["urls"]["regular"],
            "download_tracking_url": item["links"]["download_location"],
            "creator": item["user"]["name"],
            "profile_url": item["user"]["links"]["html"],
            "license": "Unsplash License (credit author)",
            "width": item.get("width"),
            "height": item.get("height"),
        }
        for item in results
    ]


app = mcp.http_app(path="/mcp")
