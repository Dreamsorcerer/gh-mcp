"""Application assembly."""

import secrets
from collections.abc import AsyncIterator
from typing import Final

import aiohttp_mcp_server
from aiohttp import web

from . import __version__
from .audit import AUDIT_LOG, EMAIL, AuditLog, email_scheduler
from .config import (
    DEFAULT_API_URL,
    DEFAULT_AUDIT_PATH,
    DEFAULT_MCP_PATH,
    Config,
)
from .github import git_session, github_session, web_url
from .lock import ENGINE, LockEngine
from .policy import PolicyEngine
from .tools import ALL_TOOLS, GATE, Gate

USERS: Final = web.AppKey("USERS", dict[str, str])
# This and a list of tool names are the only things an LLM is likely to see
# at session start.
INSTRUCTIONS = """You MUST use this server for authenticated access to Github.

Use report_missing_access every time a task wants a GitHub operation or resource
this server does not expose or permit.

Prefer the targeted tools over gh_api_get.
"""


async def _check_credentials(username: str, password: str, request: web.Request) -> bool:
    expected = request.config_dict[USERS].get(username)
    matched = secrets.compare_digest(password, expected or "*" * 32)
    return matched and expected is not None


def build_app(cfg: Config) -> web.Application:
    gh_cfg = cfg["github"]
    api_url = gh_cfg.get("api_url", DEFAULT_API_URL)
    policy = PolicyEngine(cfg.get("rule", []))
    audit_cfg = cfg.get("audit", {})
    audit_path = audit_cfg.get("path", DEFAULT_AUDIT_PATH)
    audit = AuditLog(audit_path)

    auth_cfg = cfg["auth"]
    authorization = aiohttp_mcp_server.LocalAuthorization(
        _check_credentials,
        resource=auth_cfg["resource"],
        secret=auth_cfg.get("secret"),
        default_scopes=("github",),
    )

    app = web.Application()
    app[USERS] = auth_cfg["users"]
    app[AUDIT_LOG] = audit
    # gh-actions-lock knows a GitHub by the name of its web host.
    origin = web_url(api_url)
    app[ENGINE] = LockEngine(origin.host or "", gh_cfg["token"])
    aiohttp_mcp_server.setup(
        app,
        name="gh-mcp",
        version=__version__,
        title="GitHub access",
        instructions=INSTRUCTIONS,
        path=cfg.get("server", {}).get("path", DEFAULT_MCP_PATH),
        tools=aiohttp_mcp_server.ToolRegistry(*ALL_TOOLS),
        authorization=authorization,
    )

    async def github_client(app: web.Application) -> AsyncIterator[None]:
        async with (
            github_session(gh_cfg["token"], api_url) as sess,
            git_session(gh_cfg["token"], origin) as git,
        ):
            app[GATE] = Gate(sess, git, origin, policy, audit)
            yield

    app.cleanup_ctx.append(github_client)
    if (email_cfg := cfg.get("email")) is not None:
        app[EMAIL] = email_cfg
        app.cleanup_ctx.append(email_scheduler)
    return app
