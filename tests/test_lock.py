import base64
import errno
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from conftest import FakeGitHub, MakeApp, call_tool, tool_error
from pytest_aiohttp import AiohttpServer
from test_git import GIT_RULE, add_git_routes, writes
from test_tools import READ_ALL, audit_entries

from gh_mcp import lock
from gh_mcp.config import Rule

RULES = [READ_ALL, GIT_RULE]
DIR, FILE, EXECUTABLE, SYMLINK, SUBMODULE = "040000", "100644", "100755", "120000", "160000"
LOCKFILE = ".github/workflows/actions.lock"
CI = ".github/workflows/ci.yml"
OLD_CI = "steps:\n  - uses: actions/checkout@v4\n"
NEW_CI = "steps:\n  - uses: actions/checkout@v4.4.0\n"
NEW_LOCK = "version: 'v0.0.3'\n"

# The branch agent/fix: path -> (mode, content).
Branch = Mapping[str, tuple[str, bytes]]
BRANCH: Branch = {
    ".github": (DIR, b""),
    ".github/dependabot.yml": (FILE, b"version: 2\r\n"),
    ".github/workflows": (DIR, b""),
    LOCKFILE: (FILE, b"version: 'v0.0.2'\n"),
    CI: (EXECUTABLE, OLD_CI.encode()),
    ".github/workflows/release.yaml": (FILE, b"steps:\n  - uses: $/tools/setup\n"),
    ".github/workflows/notes.txt": (FILE, b"not a workflow\n"),
    ".github/workflows/old/ci.yml": (FILE, b"nor is this\n"),
    "action.yaml": (FILE, b"runs: {using: node24}\n"),
    # A directory, for all its name.
    "docs/action.yml": (DIR, b""),
    "docs/action.yml/README": (FILE, b"not an action\n"),
    "src/main.py": (FILE, b"print()\n"),
    "tools/setup/action.yml": (FILE, b"runs: {using: composite}\n"),
}
# What gh-actions-lock reads of it.
READ = {
    ".github/dependabot.yml": "version: 2\r\n",
    LOCKFILE: "version: 'v0.0.2'\n",
    CI: OLD_CI,
    ".github/workflows/release.yaml": "steps:\n  - uses: $/tools/setup\n",
    "action.yaml": "runs: {using: node24}\n",
    "tools/setup/action.yml": "runs: {using: composite}\n",
}
ARGS = ["--no-interactive", "--hostname", "github.com", "--json=findings"]

# Run in place of gh-actions-lock: it records what it is run with and on in
# seen.json, beside it, then does to the checkout what plan.json there says.
STAND_IN = """
import json
import os
import sys
import time
from pathlib import Path

here = Path(__file__).parent
plan = json.loads((here / "plan.json").read_text())
root = Path.cwd()
seen = {
    "args": sys.argv[1:],
    "env": dict(os.environ),
    "cwd": str(root),
    "pid": os.getpid(),
    "files": {
        file.relative_to(root).as_posix(): file.read_bytes().decode()
        for file in root.rglob("*")
        if file.is_file()
    },
}
(here / "seen.json").write_text(json.dumps(seen))
time.sleep(plan.get("sleep", 0))
for path, text in plan.get("write", {}).items():
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_bytes(text.encode())
for path in plan.get("remove", []):
    (root / path).unlink()
sys.stderr.write(plan.get("stderr", "").replace("$TOKEN", os.environ["GH_TOKEN"]))
print(plan.get("stdout", json.dumps({"findings": plan.get("findings", [])})))
sys.exit(plan.get("exit", 0))
"""


class StandIn:
    """What stands in for gh-actions-lock: its plan, and what it was last run with."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self.plan()

    def plan(self, **plan: object) -> None:
        (self._directory / "plan.json").write_text(json.dumps(plan))

    @property
    def ran(self) -> bool:
        return (self._directory / "seen.json").exists()

    @property
    def seen(self) -> dict[str, Any]:
        seen: dict[str, Any] = json.loads((self._directory / "seen.json").read_text())
        return seen


@pytest.fixture
def checkouts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where checkouts are made: a directory of its own, to show what is left of one."""
    directory = tmp_path / "checkouts"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


# The stand-in as a program: what GitHub is taken to have released.
PROGRAM = f"#!{sys.executable}{STAND_IN}".encode()
# Something else, which leaves a mark where it is kept if it is ever run.
ALTERED = f"""#!{sys.executable}
from pathlib import Path

Path(__file__).with_name("altered-ran").touch()
""".encode()


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class Releases:
    """What stands in for GitHub's releases of gh-actions-lock: what was asked of it."""

    def __init__(self) -> None:
        self.status = 200
        self.content = PROGRAM
        self.fetched: list[str] = []

    async def handler(self, request: web.Request) -> web.Response:
        self.fetched.append(request.path)
        return web.Response(status=self.status, body=self.content)


@pytest.fixture
async def releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aiohttp_server: AiohttpServer
) -> Releases:
    """Where gh-actions-lock is fetched from, by a server whose user has nothing yet.

    What it is to run on this machine is the stand-in.
    """
    releases = Releases()
    app = web.Application()
    app.router.add_get("/{path:.*}", releases.handler)
    server = await aiohttp_server(app)
    monkeypatch.setattr(lock, "_RELEASES", str(server.make_url("/download")))
    monkeypatch.setattr(lock, "_BUILDS", {os.uname().machine: ("stand-in", sha256(PROGRAM))})
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    return releases


@pytest.fixture
def kept(tmp_path: Path) -> Path:
    """Where the server keeps gh-actions-lock once fetched: in the cache of its user."""
    return tmp_path / "home" / ".cache" / "gh-mcp" / "gh-actions-lock"


@pytest.fixture
def engine(releases: Releases, kept: Path, checkouts: Path) -> StandIn:
    """What stands in for gh-actions-lock, which is there to fetch when first wanted."""
    kept.parent.mkdir(parents=True)
    return StandIn(kept.parent)


def add_branch(gh: FakeGitHub, files: Branch, *, truncated: bool = False) -> None:
    """Serve agent/fix with ``files`` as all its tree holds, listed in one go."""
    add_git_routes(gh)
    tree: list[dict[str, object]] = []
    for number, (path, (mode, content)) in enumerate(files.items()):
        sha = f"sha{number}"
        if mode == DIR:
            tree.append({"path": path, "mode": mode, "type": "tree", "sha": sha})
        elif mode == SUBMODULE:
            tree.append({"path": path, "mode": mode, "type": "commit", "sha": sha})
        else:
            tree.append(
                {"path": path, "mode": mode, "type": "blob", "sha": sha, "size": len(content)}
            )
            blob = {"content": base64.encodebytes(content).decode(), "encoding": "base64"}
            gh.add("GET", f"/repos/o/r/git/blobs/{sha}", blob)
    listing = {"sha": "tree222", "tree": tree, "truncated": truncated}
    gh.add("GET", "/repos/o/r/git/trees/tree222", listing)


def posted(gh: FakeGitHub, path: str) -> list[object]:
    return [r[3] for r in gh.requests if r[:2] == ("POST", f"/repos/o/r/git/{path}")]


async def test_lock_actions_commits_what_the_engine_changes(
    make_app: MakeApp, fake_github: FakeGitHub, engine: StandIn, audit_path: Path
) -> None:
    add_branch(fake_github, BRANCH)
    finding = {
        "workflow": CI,
        "category": "fresh-tag",
        "severity": "warning",
        "confidence": "high",
        "dependency": "actions/checkout@v4.4.0",
        "detail": "v4.4.0 was released 1 day ago",
        "doc_url": "https://github.com/github/gh-actions-lock",
    }
    engine.plan(write={LOCKFILE: NEW_LOCK, CI: NEW_CI}, findings=[finding])
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert result["structuredContent"] == {
        "sha": "commit555",
        "branch": "agent/fix",
        "url": "https://github.com/o/r/commit/commit555",
        "changed": [LOCKFILE, CI],
        "findings": [
            {
                "severity": "warning",
                "category": "fresh-tag",
                "workflow": CI,
                "dependency": "actions/checkout@v4.4.0",
                "detail": "v4.4.0 was released 1 day ago",
                "remediation": None,
            }
        ],
    }

    # The engine ran on the files it reads, as the branch has them, and no others.
    seen = engine.seen
    assert seen["files"] == READ
    assert seen["args"] == [*ARGS, "--"]
    assert seen["env"]["GH_TOKEN"] == "test-pat"
    assert seen["env"]["GH_ACTIONS_LOCK_REPO_ROOT"] == seen["cwd"]
    assert not Path(seen["cwd"]).exists()
    listed = next(r for r in fake_github.requests if r[1].endswith("/git/trees/tree222"))
    assert listed[2] == {"recursive": "1"}

    # What it changed is committed, the workflow as executable as it was.
    assert posted(fake_github, "blobs") == [
        {"content": NEW_LOCK, "encoding": "utf-8"},
        {"content": NEW_CI, "encoding": "utf-8"},
    ]
    assert posted(fake_github, "trees") == [
        {
            "base_tree": "tree222",
            "tree": [
                {"path": LOCKFILE, "mode": FILE, "type": "blob", "sha": "blob333"},
                {"path": CI, "mode": EXECUTABLE, "type": "blob", "sha": "blob333"},
            ],
        }
    ]
    assert posted(fake_github, "commits") == [
        {
            "message": "[agent] Update the Actions lockfile",
            "tree": "tree444",
            "parents": ["head111"],
        }
    ]
    (entry,) = audit_entries(audit_path)
    assert entry["tool"] == "lock_actions"
    assert entry["action"] == "git:commit"
    assert entry["url"] == "https://github.com/o/r/commit/commit555"


async def test_lock_actions_options_and_nothing_to_commit(
    make_app: MakeApp, fake_github: FakeGitHub, engine: StandIn
) -> None:
    add_branch(fake_github, BRANCH)
    client = await make_app(RULES)
    result = await call_tool(
        client,
        "lock_actions",
        {
            "repo": "o/r",
            "branch": "fix",
            "workflows": [CI],
            "relock": True,
            "narrow": False,
            "local_actions": "migrate",
        },
    )
    assert engine.seen["args"] == [
        *ARGS, "--relock", "--no-narrow", "--migrate-local-actions", "--", CI
    ]
    assert result["structuredContent"] == {
        "sha": "head111",
        "branch": "agent/fix",
        "url": "https://github.com/o/r/tree/agent/fix",
        "changed": [],
        "findings": [],
    }
    assert not writes(fake_github)


async def test_lock_actions_runs_the_engine_as_set_up_here(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    engine: StandIn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever the server's own environment would have the engine do."""
    add_branch(fake_github, BRANCH)
    unwanted = {
        # It would lock the workflows there, in place of the branch's.
        "GH_ACTIONS_LOCK_WORKFLOWS_DIR": "/elsewhere",
        "GH_ACTIONS_LOCK_INSECURE": "1",
        "GH_ACTIONS_LOCK_DEPENDABOT_PROXY": "1",
        "GH_TOKEN": "another-token",
        "GITHUB_TOKEN": "another-token",
        "CI": "true",
        "GITHUB_ACTIONS": "true",
    }
    for name, value in unwanted.items():
        monkeypatch.setenv(name, value)
    # The rest is kept: reaching GitHub may depend on it.
    monkeypatch.setenv("NO_PROXY", "internal.test")
    client = await make_app(RULES)
    await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    env = engine.seen["env"]
    assert unwanted.keys() & env.keys() == {"GH_TOKEN"}
    assert env["GH_TOKEN"] == "test-pat"
    assert env["GH_ACTIONS_LOCK_REPO_ROOT"] == engine.seen["cwd"]
    assert env["NO_PROXY"] == "internal.test"


async def test_lock_actions_removes_a_lockfile_left_empty(
    make_app: MakeApp, fake_github: FakeGitHub, engine: StandIn
) -> None:
    add_branch(fake_github, BRANCH)
    engine.plan(remove=[LOCKFILE])
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert result["structuredContent"]["changed"] == [LOCKFILE]
    assert posted(fake_github, "trees") == [
        {
            "base_tree": "tree222",
            "tree": [{"path": LOCKFILE, "mode": FILE, "type": "blob", "sha": None}],
        }
    ]


async def test_lock_actions_reports_what_the_engine_cannot_fix(
    make_app: MakeApp, fake_github: FakeGitHub, engine: StandIn, audit_path: Path
) -> None:
    add_branch(fake_github, BRANCH)
    engine.plan(
        exit=1,
        findings=[
            {
                "workflow": CI,
                "category": "ref-missing",
                "severity": "error",
                "dependency": "actions/checkout@v9",
                "detail": "ref v9 does not exist in actions/checkout",
                "remediation": "point `uses:` at a tag or branch that exists",
            },
            # What this run would have fixed, had it written anything.
            {
                "workflow": ".github/workflows/release.yaml",
                "category": "not-pinned",
                "severity": "error",
                "detail": "workflow has no lockfile entry",
                "remediation": "run `gh actions-lock` to add it",
            },
            {"workflow": "", "category": "fresh-tag", "severity": "warning", "detail": "x"},
        ],
    )
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert tool_error(result) == (
        "gh-actions-lock changed nothing, as it cannot fix:\n"
        f"- {CI}: actions/checkout@v9: ref v9 does not exist in actions/checkout"
        " (ref-missing): point `uses:` at a tag or branch that exists"
    )
    assert not writes(fake_github)
    (entry,) = audit_entries(audit_path)
    assert entry["decision"] == "error"


async def test_lock_actions_engine_failure_does_not_give_the_token_away(
    make_app: MakeApp, fake_github: FakeGitHub, engine: StandIn
) -> None:
    add_branch(fake_github, BRANCH)
    engine.plan(exit=2, stderr="Scanning 2 workflows\nHTTP 401 for token $TOKEN\n")
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert tool_error(result) == (
        "gh-actions-lock failed (exit 2): Scanning 2 workflows\nHTTP 401 for token ***"
    )
    assert not writes(fake_github)


@pytest.mark.parametrize(
    "reads",
    [
        [Rule(actions=["*:read"], repos=["o/*"])],
        # The workflows could use an action of the repository kept from it.
        [Rule(actions=["code:read"], repos=["secret/*"], effect="deny"), READ_ALL],
    ],
)
async def test_lock_actions_needs_every_repository_readable(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    engine: StandIn,
    audit_path: Path,
    reads: list[Rule],
) -> None:
    add_branch(fake_github, BRANCH)
    client = await make_app([*reads, GIT_RULE])
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert "lock_actions requires code:read on every repository" in tool_error(result)
    assert not fake_github.requests
    assert not engine.ran
    (entry,) = audit_entries(audit_path)
    assert (entry["decision"], entry["resource"]) == ("deny", "o/r")


@pytest.mark.parametrize(
    ("files", "truncated", "error"),
    [
        # Either would be copied to somewhere outside the checkout.
        ({"../outside/action.yml": (FILE, b"x")}, False, "is no path for a file"),
        ({"/outside/action.yml": (FILE, b"x")}, False, "is no path for a file"),
        # Neither is copied: followed, a link could lead anywhere.
        ({CI: (SYMLINK, b"/etc/passwd")}, False, f"{CI} is a symlink or a submodule"),
        ({"vendored/action.yml": (SUBMODULE, b"")}, False, "is a symlink or a submodule"),
        ({CI: (FILE, bytes(1024 * 1024 + 1))}, False, f"{CI} is over 1048576 bytes"),
        ({CI: (FILE, b"x")}, True, "o/r has more files than GitHub lists at once"),
        (
            {f"a{number}/action.yml": (FILE, b"x") for number in range(201)},
            False,
            "o/r has over 200 workflow and action files",
        ),
    ],
)
async def test_lock_actions_refuses_a_branch_it_cannot_copy(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    engine: StandIn,
    checkouts: Path,
    files: Branch,
    truncated: bool,
    error: str,
) -> None:
    add_branch(fake_github, {**BRANCH, **files}, truncated=truncated)
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert error in tool_error(result)
    assert not engine.ran
    assert not writes(fake_github)
    # Nothing is left of the checkout, nor anywhere about it.
    assert not list(checkouts.iterdir())


@pytest.mark.parametrize(
    "workflow",
    [
        "--accept-moved",
        ".github/workflows/missing.yml",
        ".github/workflows/notes.txt",
        "tools/setup/action.yml",
        LOCKFILE,
    ],
)
async def test_lock_actions_locks_only_workflows_the_branch_has(
    make_app: MakeApp, fake_github: FakeGitHub, engine: StandIn, workflow: str
) -> None:
    add_branch(fake_github, BRANCH)
    client = await make_app(RULES)
    result = await call_tool(
        client, "lock_actions", {"repo": "o/r", "branch": "fix", "workflows": [workflow]}
    )
    assert f"No workflow {workflow}" in tool_error(result)
    assert not engine.ran


async def test_lock_actions_stops_an_engine_that_does_not_finish(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    engine: StandIn,
    checkouts: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_branch(fake_github, BRANCH)
    engine.plan(sleep=60)
    monkeypatch.setattr(lock, "_TIMEOUT", 1)
    client = await make_app(RULES)
    started = time.monotonic()
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert "gh-actions-lock did not finish within 1 seconds" in tool_error(result)
    # It was stopped, not waited for: no longer running, well before it would end.
    assert time.monotonic() - started < 30
    with pytest.raises(ProcessLookupError):
        os.kill(engine.seen["pid"], 0)
    assert not list(checkouts.iterdir())
    assert not writes(fake_github)


async def test_lock_actions_fetches_the_engine_it_runs(
    make_app: MakeApp, fake_github: FakeGitHub, releases: Releases, engine: StandIn, kept: Path
) -> None:
    """Once: it is kept, and run again for as long as it is what was fetched."""
    add_branch(fake_github, BRANCH)
    client = await make_app(RULES)
    for _ in range(2):
        result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
        assert result["structuredContent"]["changed"] == []
    assert releases.fetched == [f"/download/{lock._VERSION}/stand-in"]
    assert kept.read_bytes() == PROGRAM
    # Nothing else is left of fetching it, beside what the stand-in keeps there.
    assert {file.name for file in kept.parent.iterdir()} == {
        kept.name,
        "plan.json",
        "seen.json",
    }


async def test_lock_actions_fetches_again_what_is_not_the_engine(
    make_app: MakeApp, fake_github: FakeGitHub, releases: Releases, engine: StandIn, kept: Path
) -> None:
    """Whatever else is where it is kept is not run, to be given the server's token."""
    add_branch(fake_github, BRANCH)
    kept.write_bytes(ALTERED)
    kept.chmod(0o755)
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert result["structuredContent"]["changed"] == []
    assert not kept.with_name("altered-ran").exists()
    assert kept.read_bytes() == PROGRAM
    assert len(releases.fetched) == 1


def engine_log(caplog: pytest.LogCaptureFixture) -> str:
    """The one thing logged of the engine, which is a warning."""
    (record,) = (r for r in caplog.records if r.name == "gh_mcp")
    assert record.levelno == logging.WARNING
    return record.getMessage()


@pytest.mark.parametrize(
    ("status", "content", "why"),
    [
        pytest.param(404, PROGRAM, "404", id="missing"),
        # Not what was released: that is not kept, let alone run.
        pytest.param(200, ALTERED, f"{len(ALTERED)} bytes", id="altered"),
    ],
)
async def test_lock_actions_without_the_engine_to_fetch(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    releases: Releases,
    engine: StandIn,
    kept: Path,
    checkouts: Path,
    caplog: pytest.LogCaptureFixture,
    status: int,
    content: bytes,
    why: str,
) -> None:
    add_branch(fake_github, BRANCH)
    releases.status, releases.content = status, content
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert "gh-actions-lock could not be fetched for this server" in tool_error(result)
    # Whoever runs the server is told where it was not to be had from, and why.
    logged = engine_log(caplog)
    assert f"/download/{lock._VERSION}/stand-in" in logged
    assert why in logged
    assert [file.name for file in kept.parent.iterdir()] == ["plan.json"]
    assert not writes(fake_github)
    assert not list(checkouts.iterdir())


async def test_lock_actions_with_nowhere_to_keep_the_engine(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    releases: Releases,
    kept: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """As for a user whose home the server is not let write to."""
    add_branch(fake_github, BRANCH)
    cache = kept.parent.parent
    cache.parent.mkdir()
    cache.write_text("no directory")
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert "gh-actions-lock could not be fetched for this server" in tool_error(result)
    assert str(kept) in engine_log(caplog)
    assert not writes(fake_github)


async def test_lock_actions_on_a_machine_the_engine_is_not_released_for(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    releases: Releases,
    engine: StandIn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_branch(fake_github, BRANCH)
    monkeypatch.setattr(lock, "_BUILDS", {"another": ("stand-in", sha256(PROGRAM))})
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert tool_error(result) == (
        "gh-actions-lock is not released for the machine this server is on"
        f" ({os.uname().machine})"
    )
    assert not releases.fetched
    assert not writes(fake_github)


async def test_lock_actions_with_an_engine_that_cannot_be_run(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    releases: Releases,
    engine: StandIn,
    kept: Path,
    checkouts: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_branch(fake_github, BRANCH)
    releases.content = b"released for another machine"
    monkeypatch.setattr(
        lock, "_BUILDS", {os.uname().machine: ("stand-in", sha256(releases.content))}
    )
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert tool_error(result) == (
        f"gh-actions-lock cannot be run on this server: {os.strerror(errno.ENOEXEC)}"
    )
    assert str(kept) in engine_log(caplog)
    assert not writes(fake_github)
    assert not list(checkouts.iterdir())


@pytest.mark.parametrize(
    ("cache", "kept_in"),
    [
        ("{tmp}/elsewhere", "elsewhere/gh-mcp"),
        # No absolute path, so not one to go by.
        ("elsewhere", "home/.cache/gh-mcp"),
    ],
)
async def test_lock_actions_keeps_the_engine_in_the_cache_of_its_user(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    releases: Releases,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache: str,
    kept_in: str,
) -> None:
    """Which ``XDG_CACHE_HOME`` names, in place of the one in its home."""
    add_branch(fake_github, BRANCH)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", cache.format(tmp=tmp_path))
    directory = tmp_path / kept_in
    directory.mkdir(parents=True)
    engine = StandIn(directory)
    client = await make_app(RULES)
    result = await call_tool(client, "lock_actions", {"repo": "o/r", "branch": "fix"})
    assert result["structuredContent"]["changed"] == []
    assert engine.seen["files"] == READ
    assert (directory / "gh-actions-lock").read_bytes() == PROGRAM
