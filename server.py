
import os
import time
import asyncio
import random
import httpx

from collections import OrderedDict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from fastmcp import FastMCP
from fastmcp.server.auth import StaticTokenVerifier


# ==================================================
# Environment configuration
# ==================================================

MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")
UNSPLASH_KEY = os.environ.get("UNSPLASH_ACCESS_KEY", "")

OPENVERSE_CLIENT_ID = os.environ.get(
    "OPENVERSE_CLIENT_ID", ""
)

OPENVERSE_CLIENT_SECRET = os.environ.get(
    "OPENVERSE_CLIENT_SECRET", ""
)

if not MCP_AUTH_TOKEN:
    raise RuntimeError("MCP_AUTH_TOKEN is required")

if bool(OPENVERSE_CLIENT_ID) != bool(OPENVERSE_CLIENT_SECRET):
    raise RuntimeError(
        "Both Openverse credentials must be configured."
    )


# ==================================================
# API endpoints and settings
# ==================================================

OPENVERSE_SEARCH_URL = (
    "https://api.openverse.org/v1/images/"
)

OPENVERSE_TOKEN_URL = (
    "https://api.openverse.org/v1/auth_tokens/token/"
)

UNSPLASH_SEARCH_URL = (
    "https://api.unsplash.com/search/photos"
)

USER_AGENT = "stock-media-mcp/2.0"

MAX_RETRIES = 2
MAX_RETRY_WAIT = 15

CACHE_TTL = 1800
CACHE_MAX_ENTRIES = 256

_search_cache = OrderedDict()
_search_lock = asyncio.Lock()

_access_token = None
_token_expires_at = 0
_token_lock = asyncio.Lock()

_openverse_blocked_until = 0


# ==================================================
# MCP authentication
# ==================================================

auth = StaticTokenVerifier(
    tokens={
        MCP_AUTH_TOKEN: {
            "sub": "claude-web",
            "client_id": "claude-web",
        }
    }
)

mcp = FastMCP("stock-media", auth=auth)


# ==================================================
# Openverse OAuth2 authentication
# ==================================================

async def get_openverse_token(
    client: httpx.AsyncClient,
) -> str | None:

    global _access_token, _token_expires_at

    if not OPENVERSE_CLIENT_ID:
        return None

    async with _token_lock:

        if (
            _access_token
            and time.monotonic() < _token_expires_at
        ):
            return _access_token

        response = await client.post(
            OPENVERSE_TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": OPENVERSE_CLIENT_ID,
                "client_secret": OPENVERSE_CLIENT_SECRET,
            },
        )

        if response.status_code == 429:
            raise RuntimeError(
                "Openverse authentication is rate limited."
            )

        if response.is_error:
            raise RuntimeError(
                "Openverse authentication failed: "
                f"HTTP {response.status_code}"
            )

        data = response.json()

        _access_token = data["access_token"]

        _token_expires_at = (
            time.monotonic()
            + max(1, int(data["expires_in"]) - 60)
        )

        return _access_token


# ==================================================
# Retry-After handling
# ==================================================

def get_retry_delay(
    response: httpx.Response,
    attempt: int,
) -> float:

    retry_after = response.headers.get("Retry-After")

    if retry_after:

        try:
            return max(0, float(retry_after))

        except ValueError:
            try:
                retry_date = parsedate_to_datetime(
                    retry_after
                )

                if retry_date.tzinfo is None:
                    retry_date = retry_date.replace(
                        tzinfo=timezone.utc
                    )

                return max(
                    0,
                    (
                        retry_date
                        - datetime.now(timezone.utc)
                    ).total_seconds(),
                )

            except (ValueError, TypeError):
                pass

    return (2 ** attempt) * 2 + random.uniform(0, 1)


# ==================================================
# Openverse request with bounded retries
# ==================================================

async def fetch_openverse(
    client: httpx.AsyncClient,
    params: dict,
) -> dict:

    global _access_token
    global _openverse_blocked_until

    refreshed_token = False

    for attempt in range(MAX_RETRIES + 1):

        remaining = (
            _openverse_blocked_until - time.monotonic()
        )

        if remaining > 0:
            raise RuntimeError(
                "Openverse rate-limit cooldown active. "
                f"Retry after {int(remaining) + 1} seconds."
            )

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }

        token = await get_openverse_token(client)

        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            response = await client.get(
                OPENVERSE_SEARCH_URL,
                params=params,
                headers=headers,
            )

        except httpx.RequestError:

            if attempt == MAX_RETRIES:
                raise RuntimeError(
                    "Openverse network request failed."
                )

            await asyncio.sleep(2 ** attempt)
            continue

        if response.status_code == 200:
            return response.json()

        # Refresh an invalid or expired access token.
        if (
            response.status_code == 401
            and token
            and not refreshed_token
            and attempt < MAX_RETRIES
        ):
            _access_token = None
            refreshed_token = True
            continue

        # Rate limiting
        if response.status_code == 429:

            delay = get_retry_delay(response, attempt)

            if (
                delay > MAX_RETRY_WAIT
                or attempt == MAX_RETRIES
            ):
                cooldown = max(delay, 60)

                _openverse_blocked_until = (
                    time.monotonic() + cooldown
                )

                raise RuntimeError(
                    "Openverse rate limit reached. "
                    f"Retry after {int(cooldown)} seconds."
                )

            await asyncio.sleep(delay)
            continue

        # Temporary upstream failures
        if response.status_code in (500, 502, 503, 504):

            delay = get_retry_delay(response, attempt)

            if (
                attempt == MAX_RETRIES
                or delay > MAX_RETRY_WAIT
            ):
                raise RuntimeError(
                    "Openverse temporarily unavailable: "
                    f"HTTP {response.status_code}"
                )

            await asyncio.sleep(delay)
            continue

        raise RuntimeError(
            f"Openverse API error: HTTP "
            f"{response.status_code}"
        )

    raise RuntimeError("Openverse request failed.")


# ==================================================
# In-memory search cache
# ==================================================

def get_cached_result(key):

    entry = _search_cache.get(key)

    if entry is None:
        return None

    expires_at, result = entry

    if time.monotonic() >= expires_at:
        _search_cache.pop(key, None)
        return None

    _search_cache.move_to_end(key)

    return result


def save_cached_result(key, result):

    _search_cache[key] = (
        time.monotonic() + CACHE_TTL,
        result,
    )

    _search_cache.move_to_end(key)

    while len(_search_cache) > CACHE_MAX_ENTRIES:
        _search_cache.popitem(last=False)


# ==================================================
# Openverse image search V2
# ==================================================

@mcp.tool
async def search_openverse_v2(
    query: str,
    aspect_ratio: str = "wide",
    commercial_only: bool = True,
    wikimedia_first: bool = True,
    min_width: int = 1920,
    min_height: int = 1080,
    prefer_16_9: bool = True,
    page_size: int = 5,
) -> list[dict]:
    """
    Search openly licensed images for video production.

    Defaults to Full HD images, prioritizes Wikimedia,
    and prefers images close to a 16:9 aspect ratio.

    Supports caching, authenticated Openverse requests,
    and bounded rate-limit retries.

    Returns image URLs, dimensions, license information,
    attribution, and source landing pages.
    """

    query = query.strip()

    if not query or len(query) > 200:
        raise ValueError(
            "Query must contain 1 to 200 characters."
        )

    if aspect_ratio not in ("wide", "square", "tall"):
        raise ValueError("Invalid aspect_ratio.")

    if min_width < 1 or min_height < 1:
        raise ValueError("Dimensions must be positive.")

    page_size = min(max(1, page_size), 20)

    cache_key = (
        query,
        aspect_ratio,
        commercial_only,
        wikimedia_first,
        min_width,
        min_height,
        prefer_16_9,
        page_size,
    )

    async with _search_lock:

        cached = get_cached_result(cache_key)

        if cached is not None:
            return cached

        params = {
            "q": query,
            "page_size": 20,
            "aspect_ratio": aspect_ratio,
        }

        if min_width >= 1920 and min_height >= 1080:
            params["size"] = "large"

        if commercial_only:
            params["license_type"] = (
                "commercial,modification"
            )

        async with httpx.AsyncClient(
            timeout=20,
        ) as client:

            data = await fetch_openverse(
                client,
                params,
            )

        items = data.get("results", [])
        cleaned = []
        seen_urls = set()

        for item in items:

            width = item.get("width") or 0
            height = item.get("height") or 0
            url = item.get("url")

            if not url or url in seen_urls:
                continue

            if width < min_width or height < min_height:
                continue

            license_name = (
                item.get("license") or ""
            ).lower()

            # Explicitly exclude noncommercial and
            # no-derivatives licenses in commercial mode.
            if commercial_only and license_name not in {
                "by",
                "by-sa",
                "cc0",
                "pdm",
            }:
                continue

            seen_urls.add(url)

            source_name = (
                item.get("source") or "openverse"
            ).lower()

            ratio = width / height

            ratio_distance = abs(ratio - (16 / 9))

            hd_ready = width >= 1920 and height >= 1080

            cleaned.append({
                "source": source_name,
                "title": item.get("title"),
                "url": url,
                "landing_url": item.get(
                    "foreign_landing_url"
                ),
                "creator": item.get("creator"),
                "creator_url": item.get("creator_url"),
                "license": (
                    f"{license_name} "
                    f"{item.get('license_version') or ''}"
                ).strip(),
                "license_url": item.get("license_url"),
                "attribution": item.get("attribution"),
                "width": width,
                "height": height,
                "aspect_ratio": round(ratio, 3),
                "near_16_9": ratio_distance <= 0.15,
                "hd_ready": hd_ready,
                "share_alike": license_name == "by-sa",
            })

        cleaned.sort(
            key=lambda item: (
                wikimedia_first
                and item["source"] == "wikimedia",
                item["hd_ready"],
                (
                    -abs(item["aspect_ratio"] - (16 / 9))
                    if prefer_16_9
                    else 0
                ),
                item["width"] * item["height"],
            ),
            reverse=True,
        )

        result = cleaned[:page_size]

        save_cached_result(cache_key, result)

        return result


# ==================================================
# Unsplash manual fallback
# ==================================================

@mcp.tool
async def search_unsplash_manual(
    query: str,
    user_confirmed: bool = False,
    orientation: str = "landscape",
    per_page: int = 3,
) -> list[dict]:
    """
    Manual fallback only.

    Requires explicit user permission before searching.
    Search results are not automatically downloaded.
    """

    if not user_confirmed:
        raise ValueError(
            "Unsplash is restricted to manual picks. "
            "Ask the user before calling this tool."
        )

    if not UNSPLASH_KEY:
        raise ValueError(
            "UNSPLASH_ACCESS_KEY is not configured."
        )

    headers = {
        "Authorization": f"Client-ID {UNSPLASH_KEY}",
        "Accept-Version": "v1",
    }

    params = {
        "query": query,
        "orientation": orientation,
        "per_page": min(max(1, per_page), 5),
    }

    async with httpx.AsyncClient(
        timeout=20,
    ) as client:

        response = await client.get(
            UNSPLASH_SEARCH_URL,
            headers=headers,
            params=params,
        )

        if response.status_code == 429:
            raise RuntimeError(
                "Unsplash API rate limit reached."
            )

        if response.is_error:
            raise RuntimeError(
                f"Unsplash API error: "
                f"HTTP {response.status_code}"
            )

        results = response.json().get("results", [])

    return [
        {
            "source": "unsplash",
            "photo_id": item["id"],
            "url": item["urls"]["regular"],
            "full_url": item["urls"]["full"],
            "landing_url": item["links"]["html"],
            "download_tracking_url": (
                item["links"]["download_location"]
            ),
            "creator": item["user"]["name"],
            "profile_url": item["user"]["links"]["html"],
            "license": "Unsplash License",
            "width": item.get("width"),
            "height": item.get("height"),
        }
        for item in results
    ]


# ==================================================
# Unsplash download tracking
# ==================================================

@mcp.tool
async def track_unsplash_download(
    photo_id: str,
    user_confirmed: bool = False,
) -> dict:
    """
    Register a user-selected Unsplash image download.

    Call only when the user explicitly selects an image
    for downloading or use in their project.
    """

    if not user_confirmed:
        raise ValueError(
            "Explicit user confirmation is required."
        )

    if not UNSPLASH_KEY:
        raise ValueError(
            "UNSPLASH_ACCESS_KEY is not configured."
        )

    if (
        not photo_id
        or len(photo_id) > 100
        or not all(
            char.isascii()
            and (char.isalnum() or char in "-_")
            for char in photo_id
        )
    ):
        raise ValueError("Invalid Unsplash photo ID.")

    tracking_url = (
        f"https://api.unsplash.com/photos/"
        f"{photo_id}/download"
    )

    async with httpx.AsyncClient(
        timeout=20,
    ) as client:

        response = await client.get(
            tracking_url,
            headers={
                "Authorization": (
                    f"Client-ID {UNSPLASH_KEY}"
                ),
                "Accept-Version": "v1",
            },
        )

        if response.is_error:
            raise RuntimeError(
                "Unsplash download tracking failed: "
                f"HTTP {response.status_code}"
            )

        return {
            "tracked": True,
            "photo_id": photo_id,
            "download_url": response.json().get("url"),
        }


# ==================================================
# HTTP MCP application
# ==================================================

app = mcp.http_app(path="/mcp")
