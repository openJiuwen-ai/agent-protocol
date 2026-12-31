"""Organization center directory lookup using the ARD contract."""
import asyncio
import re
from urllib.parse import urlsplit

import httpx


class DirectoryUnavailable(RuntimeError):
    """An ARD request failed before a usable response was returned."""


class OrganizationDirectory:
    def __init__(self, base_url: str, client: httpx.AsyncClient, *, allow_loopback_http=False):
        endpoint = urlsplit(base_url)
        local_http = allow_loopback_http and endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1"
        if ((endpoint.scheme != "https" and not local_http) or not endpoint.hostname
                or endpoint.username is not None or endpoint.query or endpoint.fragment):
            raise ValueError("Expected a trusted HTTPS organization center URL")
        self._endpoint = base_url.rstrip("/") + "/ard/v1"
        self._client = client

    async def find_account(self, account: str) -> dict | None:
        """Return the account's ARD entry, including its current Agent Card."""
        if not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9.-]+", account) or account in (".", ".."):
            raise ValueError("Invalid organization account")
        data = await self._request(
            "GET", "/agents",
            params={"filter": f"displayName = '{account.lower()}'"},
        )
        items = data.get("items")
        if not isinstance(items, list) or len(items) > 1:
            raise ValueError("Invalid ARD account lookup response")
        if not items:
            return None
        entry = items[0]
        if not isinstance(entry, dict) or not isinstance(entry.get("data"), dict):
            raise ValueError("Missing ARD Agent Card")
        if entry["data"].get("name") != account.lower():
            raise ValueError("ARD response account does not match the lookup")
        return entry

    async def search(self, query: str, limit: int) -> list[dict]:
        data = await self._request(
            "POST", "/search", json={"query": {"text": query}, "pageSize": limit},
        )
        hits = data.get("results")
        if not isinstance(hits, list) or len(hits) > limit:
            raise ValueError("Invalid ARD search response")
        for hit in hits:
            if (not isinstance(hit, dict) or not isinstance(hit.get("identifier"), str)
                    or not isinstance(hit.get("displayName"), str)):
                raise ValueError("Invalid ARD search candidate")

        # Use the configured directory to obtain the current cards, including offline cards.
        cards = await asyncio.gather(*(self.find_account(hit["displayName"]) for hit in hits))
        return [
            {**hit, "agent": card}
            for hit, card in zip(hits, cards)
            if card is not None and card.get("identifier") == hit["identifier"]
        ]

    async def _request(self, method, path, **kwargs):
        try:
            response = await self._client.request(
                method, self._endpoint + path, follow_redirects=False, **kwargs,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if path == "/search" and exc.response.status_code == 501:
                raise DirectoryUnavailable("Registry capability search is disabled. Search by account name.") from exc
            raise DirectoryUnavailable("Registry directory request failed") from exc
        except httpx.RequestError as exc:
            raise DirectoryUnavailable("Registry directory is unreachable") from exc
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid ARD response")
        return data
