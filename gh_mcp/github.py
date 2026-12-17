import base64
import json
import logging
import re
from collections.abc import Mapping
from typing import Any, Final

from aiohttp import (
    ClientHandlerType,
    ClientRequest,
    ClientResponse,
    ClientSession,
    hdrs,
)
from aiohttp_mcp_server import ToolError
from yarl import URL

MAX_PAGES: Final = 10
# How much of an error response is logged, and is shown to the model when it
# is not GitHub's JSON: outages are answered with whole HTML pages.
_MAX_ERROR_BODY: Final = 500
# What the name and email a commit gives its author cannot have in them.
_NOT_IN_IDENTITY: Final = re.compile(r"[<>\x00-\x1f]")

logger = logging.getLogger("gh_mcp")


class GitHubError(ToolError):
    """An error response from GitHub, worded for the model to act on."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


async def _check_errors(req: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
    """Log error responses and map them to a GitHubError."""
    resp = await handler(req)
    if resp.ok:
        return resp
    body = await resp.text()
    excerpt = " ".join(body.split())
    if len(excerpt) > _MAX_ERROR_BODY:
        excerpt = excerpt[:_MAX_ERROR_BODY] + "…"
    logger.warning(
        "GitHub %s %s -> HTTP %s (request id %s): %s",
        req.method,
        # Without the query, which is what signs a download URL.
        req.url.with_query(None),
        resp.status,
        resp.headers.get("X-GitHub-Request-Id"),
        excerpt,
    )
    message = excerpt
    try:
        parsed = json.loads(body)
    except ValueError:
        pass
    else:
        if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
            message = parsed["message"]
    retry_after = resp.headers.get(hdrs.RETRY_AFTER)
    if resp.status in {403, 429} and retry_after is not None:
        raise GitHubError(
            resp.status,
            f"GitHub rate limited this call. Retry in {retry_after} seconds: {message}",
        )
    if resp.status >= 500:
        # A write may have been carried out before GitHub failed to answer it.
        advice = (
            "Retry later"
            if req.method == hdrs.METH_GET
            else "The change may have been made all the same, so check before retrying"
        )
        raise GitHubError(
            resp.status,
            f"GitHub server error (HTTP {resp.status}), usually a temporary outage"
            " (https://www.githubstatus.com) rather than a problem with the arguments."
            f" {advice}. It answered: {message}",
        )
    raise GitHubError(resp.status, f"GitHub API error (HTTP {resp.status}): {message}")


def github_session(token: str, api_url: str) -> ClientSession:
    """A session preconfigured for the GitHub REST API."""
    return ClientSession(
        base_url=api_url,
        headers={
            hdrs.ACCEPT: "application/vnd.github+json",
            hdrs.AUTHORIZATION: f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        middlewares=(_check_errors,),
    )


def web_url(api_url: str) -> URL:
    """Where GitHub itself is, going by where its API is.

    That is at "api." before the web host's name, or under a path of it.
    """
    api = URL(api_url)
    return api.origin().with_host((api.host or "").removeprefix("api."))


def git_session(token: str, origin: URL) -> ClientSession:
    """A session for git's own protocol, which GitHub serves at its web host."""
    # As git gives GitHub a token: for the password of whichever user.
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ClientSession(
        base_url=origin,
        headers={hdrs.AUTHORIZATION: f"Basic {credentials}"},
        middlewares=(_check_errors,),
    )


async def git_identity(gh: ClientSession) -> tuple[str, str]:
    """The token user's name and public email, or GitHub's stand-in address."""
    async with gh.get("/user") as resp:
        user = await resp.json()
    login: str = user["login"]
    name = _NOT_IN_IDENTITY.sub("", user.get("name") or "").strip() or login
    email = user.get("email") or f"{user['id']}+{login}@users.noreply.github.com"
    return name, _NOT_IN_IDENTITY.sub("", email)


async def paginate(
    session: ClientSession,
    path: str,
    *,
    params: Mapping[str, str] | None = None,
    limit: int,
    items_key: str | None = None,
    page: int = 1,
) -> list[Any]:
    """Follow pages until ``limit`` items (capped at :data:`MAX_PAGES` pages).

    ``items_key`` unwraps envelope responses (search, workflow runs);
    ``page`` starts at that page (pages are ``limit``-sized up to 100).
    """
    items: list[Any] = []
    per_page = min(max(limit, 1), 100)
    for page_num in range(page, page + MAX_PAGES):
        page_params = dict(params or {}) | {"per_page": str(per_page), "page": str(page_num)}
        async with session.get(path, params=page_params) as resp:
            data = await resp.json()
        if items_key is not None:
            assert isinstance(data, dict)
            data = data[items_key]
        assert isinstance(data, list)
        items.extend(data)
        if len(items) >= limit or len(data) < per_page:
            break
    return items[:limit]
