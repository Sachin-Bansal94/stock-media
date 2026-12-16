
import os
import httpx
from fastmcp import FastMCP
from fastmcp.server.auth import StaticTokenVerifier


# Environment configuration
UNSPLASH_KEY = os.environ.get("UNSPLASH_ACCESS_KEY", "")
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")

if not MCP_AUTH_TOKEN:
    raise RuntimeError("MCP_AUTH_TOKEN is required")

# Correct API endpoints
OPENVERSE_SEARCH_URL = "https://api.openverse.org/v1/images/"
UNSPLASH_SEARCH_URL = "https://api.unsplash.com/search/photos"


# MCP authentication
auth = StaticTokenVerifier(
    tokens={
        MCP_AUTH_TOKEN: {
            "sub": "claude-web",
            "client_id": "claude-web",
        }
    }
)

mcp = FastMCP("stock-media", auth=auth)


@mcp.tool
async def search_openverse(
    query: str,
    aspect_ratio: str = "wide",
    commercial_only: bool = True,
    wikimedia_first: bool = True,
    min_width: int = 1024,
    page_size: int = 10,
) -> list[dict]:
    """Primary image pool: Openverse, prioritizing Wikimedia and HD images."""

    params = {
        "q": query,
        "page_size": min(max(1, page_size), 20),
        "aspect_ratio": aspect_ratio,
    }

    if commercial_only:
        params["license_type"] = "commercial,modification"

    headers = {
        "User-Agent": "stock-media-mcp/1.0"
    }

    async with httpx.AsyncClient(
        timeout=20,
        headers=headers,
    ) as client:
        resp = await client.get(
            OPENVERSE_SEARCH_URL,
            params=params,
        )
        resp.raise_for_status()
        items = resp.json().get("results", [])

    cleaned = []

    for item in items:
        width = item.get("width") or 0

        if width < min_width:
            continue

        source_name = (item.get("source") or "").lower()

        cleaned.append({
            "source": source_name or "openverse",
            "title": item.get("title"),
            "url": item.get("url"),
            "landing_url": item.get("foreign_landing_url"),
            "creator": item.get("creator"),
            "license": (
                f"{item.get('license', '')} "
                f"{item.get('license_version', '')}"
            ).strip(),
            "width": width,
            "height": item.get("height"),
            "hd_ready": width >= 1920,
        })

    if wikimedia_first:
        cleaned.sort(
            key=lambda x: (
                x["source"] == "wikimedia",
                x["hd_ready"],
                x["width"],
            ),
            reverse=True,
        )

    return cleaned


@mcp.tool
async def search_unsplash_manual(
    query: str,
    user_confirmed: bool = False,
    orientation: str = "landscape",
    per_page: int = 3,
) -> list[dict]:
    """Manual fallback only: requires explicit user confirmation."""

    if not user_confirmed:
        raise ValueError(
            "Unsplash is restricted to manual picks. "
            "Ask the user before calling this tool."
        )

    if not UNSPLASH_KEY:
        raise ValueError("UNSPLASH_ACCESS_KEY is not configured.")

    headers = {
        "Authorization": f"Client-ID {UNSPLASH_KEY}",
        "Accept-Version": "v1",
    }

    params = {
        "query": query,
        "orientation": orientation,
        "per_page": min(max(1, per_page), 5),
    }

    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            UNSPLASH_SEARCH_URL,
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
            "license": "Unsplash License",
            "width": item.get("width"),
            "height": item.get("height"),
        }
        for item in results
    ]


# HTTP MCP application
app = mcp.http_app(path="/mcp")
