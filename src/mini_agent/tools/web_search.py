"""Optional web_search tool with pluggable SearchBackend (Tavily / Brave / SearXNG)."""

from __future__ import annotations

from abc import ABC, abstractmethod

import httpx
from pydantic import BaseModel, Field

from mini_agent.core.models import ToolResult
from mini_agent.tools.base import Tool


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: str = ""


class SearchBackend(ABC):
    """Abstract async web search backend."""

    provider_name: str = "generic"

    @abstractmethod
    async def search(self, query: str, top_k: int = 5) -> list[SearchResult]:
        """Run a web search and return structured results."""


class TavilySearchBackend(SearchBackend):
    provider_name = "tavily"
    ENDPOINT = "https://api.tavily.com/search"

    def __init__(
        self,
        api_key: str,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.timeout = timeout
        self.client = client

    async def search(self, query: str, top_k: int = 5) -> list[SearchResult]:
        payload = {
            "api_key": self.api_key,
            "query": query,
            "max_results": top_k,
        }
        if self.client is not None:
            resp = await self.client.post(self.ENDPOINT, json=payload, timeout=self.timeout)
        else:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(self.ENDPOINT, json=payload)
        resp.raise_for_status()
        data = resp.json()
        results: list[SearchResult] = []
        for item in data.get("results", [])[:top_k]:
            results.append(
                SearchResult(
                    title=str(item.get("title", "")),
                    url=str(item.get("url", "")),
                    snippet=str(item.get("content", item.get("snippet", ""))),
                )
            )
        return results


class BraveSearchBackend(SearchBackend):
    provider_name = "brave"
    ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

    def __init__(
        self,
        api_key: str,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.timeout = timeout
        self.client = client

    async def search(self, query: str, top_k: int = 5) -> list[SearchResult]:
        headers = {
            "Accept": "application/json",
            "X-Subscription-Token": self.api_key,
        }
        params = {"q": query, "count": top_k}
        if self.client is not None:
            resp = await self.client.get(
                self.ENDPOINT, headers=headers, params=params, timeout=self.timeout
            )
        else:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(self.ENDPOINT, headers=headers, params=params)
        resp.raise_for_status()
        data = resp.json()
        raw_results = data.get("web", {}).get("results", [])
        results: list[SearchResult] = []
        for item in raw_results[:top_k]:
            results.append(
                SearchResult(
                    title=str(item.get("title", "")),
                    url=str(item.get("url", "")),
                    snippet=str(item.get("description", "")),
                )
            )
        return results


class SearXNGSearchBackend(SearchBackend):
    provider_name = "searxng"

    def __init__(
        self,
        base_url: str,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.client = client

    async def search(self, query: str, top_k: int = 5) -> list[SearchResult]:
        endpoint = f"{self.base_url}/search"
        params = {"q": query, "format": "json"}
        if self.client is not None:
            resp = await self.client.get(endpoint, params=params, timeout=self.timeout)
        else:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(endpoint, params=params)
        resp.raise_for_status()
        data = resp.json()
        results: list[SearchResult] = []
        for item in data.get("results", [])[:top_k]:
            results.append(
                SearchResult(
                    title=str(item.get("title", "")),
                    url=str(item.get("url", "")),
                    snippet=str(item.get("content", "")),
                )
            )
        return results


class WebSearchArgs(BaseModel):
    query: str = Field(..., min_length=1, description="Search query string.")
    top_k: int = Field(default=5, ge=1, le=20, description="Maximum number of results to return.")


class WebSearchTool(Tool):
    """Search the web through a configured SearchBackend."""

    name = "web_search"
    description = "Search the public web and return titles, URLs, and snippets."
    args_model = WebSearchArgs

    def __init__(
        self,
        backend: SearchBackend,
        default_max_results: int = 5,
    ) -> None:
        self.backend = backend
        self.default_max_results = default_max_results

    async def run(self, args: WebSearchArgs) -> ToolResult:
        limit = min(args.top_k, max(self.default_max_results, args.top_k))
        try:
            results = await self.backend.search(args.query, top_k=limit)
        except httpx.HTTPError as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Web search ({self.backend.provider_name}) failed: {exc}",
                is_error=True,
                metadata={
                    "provider": self.backend.provider_name,
                    "error_type": type(exc).__name__,
                },
            )
        except Exception as exc:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"Web search ({self.backend.provider_name}) error: {exc}",
                is_error=True,
                metadata={
                    "provider": self.backend.provider_name,
                    "error_type": type(exc).__name__,
                },
            )

        if not results:
            return ToolResult(
                tool_call_id="",
                name=self.name,
                content=f"No results found for query: {args.query}",
                is_error=False,
                metadata={"provider": self.backend.provider_name, "count": 0},
            )

        formatted: list[str] = []
        for idx, item in enumerate(results, start=1):
            entry = f"{idx}. {item.title}\n   URL: {item.url}"
            if item.snippet:
                entry += f"\n   {item.snippet}"
            formatted.append(entry)

        return ToolResult(
            tool_call_id="",
            name=self.name,
            content="\n\n".join(formatted),
            is_error=False,
            metadata={
                "provider": self.backend.provider_name,
                "count": len(results),
            },
        )
