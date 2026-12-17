import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import aiohttp_mcp_server
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient
from pytest_aiohttp import AiohttpClient

from gh_mcp.audit import AuditLog
from gh_mcp.config import Rule
from gh_mcp.github import git_session, github_session
from gh_mcp.lock import ENGINE, LockEngine
from gh_mcp.policy import PolicyEngine
from gh_mcp.tools import ALL_TOOLS, GATE, Gate

# Bearer token and OAuth subject of the agent in auth-enabled tests, and the
# header carrying the logged-in browser user on approval-page requests.
AGENT_TOKEN = "agent-token"
SUBJECT = "sam"
BROWSER_USER_HDR = "X-Browser-User"

Client = TestClient[web.Request, web.Application]

PROTOCOL_VERSION = "2026-07-28"


class FakeGitHub:
    """A programmable fake of the GitHub REST API."""

    def __init__(self) -> None:
        # (method, path) -> (status, body, headers)
        self.routes: dict[tuple[str, str], tuple[int, object, dict[str, str]]] = {}
        # Recorded (method, path, query, json_body, headers) per request.
        self.requests: list[tuple[str, str, dict[str, str], object, dict[str, str]]] = []
        self.base_url = ""
        # Where the repositories that git itself answers for are, each at
        # "owner/name.git": what is asked of one over git's protocol.
        self.git_root: Path | None = None

    def add(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.routes[(method, path)] = (status, body, headers or {})

    async def handler(self, request: web.Request) -> web.Response:
        body = None
        if request.can_read_body and request.content_type == "application/json":
            body = await request.json()
        self.requests.append(
            (request.method, request.path, dict(request.query), body, dict(request.headers))
        )
        if self.git_root is not None and ".git/" in request.path:
            return await self._git(request)
        route = self.routes.get((request.method, request.path))
        if route is None:
            return web.json_response({"message": "Not Found"}, status=404)
        status, payload, headers = route
        if isinstance(payload, str):
            return web.Response(text=payload, status=status, headers=headers)
        return web.Response(
            text=json.dumps(payload),
            status=status,
            content_type="application/json",
            headers=headers,
        )

    async def _git(self, request: web.Request) -> web.Response:
        """Have git answer a request, as the server it comes with for HTTP does."""
        body = await request.read()
        env = {
            "PATH": os.environ["PATH"],
            # Set up as here, whatever this machine's own configuration is.
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_PROJECT_ROOT": str(self.git_root),
            "GIT_HTTP_EXPORT_ALL": "1",
            # Whose credentials the request has: git lets a known user push.
            "REMOTE_USER": "sam",
            "REQUEST_METHOD": request.method,
            "PATH_INFO": request.path,
            "QUERY_STRING": request.query_string,
            "CONTENT_TYPE": request.content_type,
            "CONTENT_LENGTH": str(len(body)),
        }
        if "Git-Protocol" in request.headers:
            env["HTTP_GIT_PROTOCOL"] = request.headers["Git-Protocol"]
        proc = await asyncio.create_subprocess_exec(
            "git",
            "http-backend",
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        answer, _ = await proc.communicate(body)
        head, _, content = answer.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n"))
        status = int(headers.pop("Status", "200").split()[0])
        return web.Response(body=content, status=status, headers=headers)


@pytest.fixture
def fake_github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path / "audit.jsonl"


MakeApp = Callable[..., Awaitable[Client]]


@pytest.fixture
def make_app(
    aiohttp_client: AiohttpClient, fake_github: FakeGitHub, audit_path: Path
) -> MakeApp:
    """An MCP endpoint wired to the fake GitHub, with the given policy rules."""

    async def maker(rules: list[Rule], *, auth: bool = False) -> Client:
        gh_app = web.Application()
        gh_app.router.add_route("*", "/{tail:.*}", fake_github.handler)
        gh_client = await aiohttp_client(gh_app)
        origin = gh_client.make_url("")
        api_url = str(origin)
        fake_github.base_url = api_url.rstrip("/")

        session = github_session("test-pat", api_url)
        git = git_session("test-pat", origin)
        app = web.Application()
        app[GATE] = Gate(session, git, origin, PolicyEngine(rules), AuditLog(audit_path))
        app[ENGINE] = LockEngine("github.com", "test-pat")
        extra: dict[str, Any] = {}
        if auth:
            # Token auth plus a header-based browser identity, standing in
            # for LocalAuthorization's login session on approval pages.
            async def validate(token: str, request: web.Request) -> aiohttp_mcp_server.TokenInfo | None:
                if token != AGENT_TOKEN:
                    return None
                return aiohttp_mcp_server.TokenInfo(scopes=frozenset({"github"}), subject=SUBJECT)

            async def browser_user(request: web.Request) -> str | None:
                return request.headers.get(BROWSER_USER_HDR)

            extra = {
                "authorization": aiohttp_mcp_server.Authorization(
                    validate,
                    resource="https://mcp.server.test",
                    auth_servers=("https://auth.server.test",),
                    default_scopes=("github",),
                ),
                "authenticate_request": browser_user,
                # The TestClient connects via loopback, not the resource host.
                "allowed_origins": ("127.0.0.1",),
            }
        aiohttp_mcp_server.setup(
            app, name="gh-mcp-test", tools=aiohttp_mcp_server.ToolRegistry(*ALL_TOOLS), **extra
        )

        async def github_client(app: web.Application) -> AsyncIterator[None]:
            async with session, git:
                yield

        app.cleanup_ctx.append(github_client)
        return await aiohttp_client(app)

    return maker


async def call_tool(
    client: Client,
    name: str,
    arguments: dict[str, object],
    *,
    token: str | None = None,
    capabilities: dict[str, object] | None = None,
    input_responses: dict[str, object] | None = None,
    request_state: str | None = None,
) -> dict[str, Any]:
    """Invoke a tool through the real MCP endpoint, returning the call result."""
    params: dict[str, object] = {
        "name": name,
        "arguments": arguments,
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": capabilities or {},
        },
    }
    if input_responses is not None:
        params["inputResponses"] = input_responses
    if request_state is not None:
        params["requestState"] = request_state
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    headers = {
        "Accept": "application/json, text/event-stream",
        "Mcp-Method": "tools/call",
        "Mcp-Name": name,
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with client.post("/mcp", json=body, headers=headers) as resp:
        assert resp.status == 200, await resp.text()
        envelope = await resp.json()
    assert "result" in envelope, envelope
    return cast(dict[str, Any], envelope["result"])


def tool_error(result: dict[str, Any]) -> str:
    assert result.get("isError"), result
    return cast(str, result["content"][0]["text"])


EXAMPLE = Path(__file__).parent.parent / "example-config.toml"
TEST_SECRET = "ab" * 32
TEST_PASSWORD = "a long random password"


@pytest.fixture
def example_config_file(tmp_path: Path) -> Path:
    """The example config with its intentionally-unparseable values filled in.

    The example file leaves ``secret`` and ``user1`` without values (invalid
    TOML) so an insecure example credential can never be copied into a real
    deployment; tests substitute known values to validate the rest.
    """
    text = EXAMPLE.read_text()
    text = text.replace("secret =  #", f'secret = "{TEST_SECRET}"  #')
    text = text.replace("user1 =  #", f'user1 = "{TEST_PASSWORD}"  #')
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path
