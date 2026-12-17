"""Cherry-pick through MCP, with real git serving both the fetch and the push."""

import base64
from pathlib import Path

import pytest
from conftest import FakeGitHub, MakeApp, call_tool, tool_error
from test_approval import BROWSER, ELICIT_COMMIT, retry, start_approval
from test_git import GIT_RULE, branch_ref
from test_push import EXECUTABLE, FILE, RECEIVE, SYMLINK, Files, files, git, rev, sha_of
from test_tools import READ_ALL, audit_entries

from gh_mcp.config import Rule

BRANCH = "agent/fix"
REF = f"refs/heads/{BRANCH}"
ARGS: dict[str, object] = {"repo": "o/r", "branch": "fix"}
AUTHOR = "A. Contributor <author@example.org> 1600000000 +0530"


@pytest.fixture
def repo(tmp_path: Path, fake_github: FakeGitHub) -> Path:
    repo = tmp_path / "o" / "r.git"
    repo.mkdir(parents=True)
    git(repo, "init", "--quiet", "--bare")
    git(repo, "config", "receive.fsckObjects", "true")
    git(repo, "config", "uploadpack.allowFilter", "true")
    git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    fake_github.git_root = tmp_path
    fake_github.add("GET", "/user", {"login": "sam", "id": 7})
    return repo


def commit(repo: Path, contents: Files, *parents: str, message: str = "Fix\n") -> str:
    """A commit with a known author, distinct from whoever committed it."""
    entries = bytearray()
    for path, (mode, content) in contents.items():
        blob = sha_of(repo, "hash-object", "-w", "--stdin", stdin=content)
        entries += f"{mode} blob {blob}\t{path}\0".encode()
    tree = sha_of(repo, "mktree", "-z", stdin=bytes(entries))
    headers = [
        f"tree {tree}",
        *(f"parent {parent}" for parent in parents),
        f"author {AUTHOR}",
        "committer Other <other@example.org> 1600000100 +0000",
    ]
    raw = "\n".join([*headers, "", message]).encode()
    return sha_of(repo, "hash-object", "-w", "-t", "commit", "--stdin", stdin=raw)


def serve(gh: FakeGitHub, repo: Path, head: str, source: str) -> None:
    git(repo, "update-ref", REF, head)
    git(repo, "update-ref", "refs/heads/main", source)
    gh.add("GET", f"/repos/o/r/git/{REF}", branch_ref(BRANCH, head))


async def test_only_the_picked_change_follows_a_rename(
    make_app: MakeApp, fake_github: FakeGitHub, repo: Path, audit_path: Path
) -> None:
    original = b"one\ntwo\nthree\nfour\nfive\nsix\nseven\n"
    common = {"old": (FILE, original), "obsolete": (FILE, b"remove me")}
    base = commit(repo, common)
    prior = {"not-picked": (FILE, b"from an earlier commit")}
    parent = commit(repo, {**common, **prior}, base)
    added = {"tool": (EXECUTABLE, b"\0\xff"), "link": (SYMLINK, b"tool")}
    source = commit(
        repo,
        {**prior, **added, "old": (FILE, original.replace(b"one", b"1"))},
        parent,
        message="Fix one\n\nMore detail.\n",
    )
    local = {"local": (FILE, b"keep")}
    renamed = original.replace(b"seven", b"7")
    head = commit(
        repo, {**local, "new": (FILE, renamed), "obsolete": common["obsolete"]}, base
    )
    serve(fake_github, repo, head, source)
    client = await make_app([READ_ALL, GIT_RULE])
    result = await call_tool(client, "cherry_pick", {**ARGS, "sha": source.upper()})
    picked = rev(repo, REF)
    url = f"https://github.com/o/r/commit/{picked}"
    assert result["structuredContent"] == {"sha": picked, "branch": BRANCH, "url": url}
    assert files(repo, picked) == {
        **local,
        **added,
        "new": (FILE, renamed.replace(b"one", b"1")),
    }
    assert rev(repo, "main") == source
    headers, message = git(repo, "cat-file", "commit", picked).decode().split("\n\n", 1)
    assert headers.splitlines()[1:3] == [f"parent {head}", f"author {AUTHOR}"]
    assert headers.splitlines()[3].startswith(
        "committer sam <7+sam@users.noreply.github.com> "
    )
    assert (
        message
        == f"[agent] Fix one\n\nMore detail.\n\n(cherry picked from commit {source})\n"
    )
    git(repo, "fsck", "--strict", "--no-dangling")
    (entry,) = audit_entries(audit_path)
    assert (entry["tool"], entry["action"], entry["url"]) == (
        "cherry_pick",
        "git:commit",
        url,
    )
    auth = "Basic " + base64.b64encode(b"x-access-token:test-pat").decode()
    for _, path, _, _, headers_sent in fake_github.requests:
        if path.startswith("/o/r.git/"):
            assert headers_sent["Authorization"] == auth


async def test_conflicts_are_resolved_before_pushing(
    make_app: MakeApp, fake_github: FakeGitHub, repo: Path, audit_path: Path
) -> None:
    common = {name: (FILE, b"old") for name in ("a", "b", "c", "d")}
    base = commit(repo, common)
    ours = {name: (FILE, b"here") for name in common}
    ours["a"] = (EXECUTABLE, b"here")
    head = commit(repo, ours, base)
    theirs = {name: (FILE, b"there") for name in ("a", "b", "d", "added")}
    source = commit(repo, theirs, base, message="[agent] Already marked\n")
    serve(fake_github, repo, head, source)
    args = {**ARGS, "sha": source}
    client = await make_app([READ_ALL, GIT_RULE])
    error = tool_error(await call_tool(client, "cherry_pick", args))
    assert "Cherry-pick conflict: a, b, c, d" in error
    assert all(sha in error for sha in (base, head, source))
    assert audit_entries(audit_path)[0]["decision"] == "error"
    resolutions = [
        {"path": "a", "content": "merged"},
        {"path": "b", "take": "commit"},
        {"path": "c", "take": "commit"},  # deleted
        {"path": "d", "take": "branch"},
    ]
    for extra, why in [
        ({"path": "added", "content": "unrelated"}, "Not in conflict: added"),
        (resolutions[0], "only once"),
    ]:
        invalid = await call_tool(
            client, "cherry_pick", {**args, "resolutions": [*resolutions, extra]}
        )
        assert why in tool_error(invalid)
    assert rev(repo, REF) == head
    assert not any(r[:2] == RECEIVE for r in fake_github.requests)
    result = await call_tool(client, "cherry_pick", {**args, "resolutions": resolutions})
    picked = result["structuredContent"]["sha"]
    assert rev(repo, REF) == picked
    assert files(repo, picked) == {
        "a": (EXECUTABLE, b"merged"),
        "b": theirs["b"],
        "d": ours["d"],
        "added": theirs["added"],
    }
    assert sha_of(repo, "log", "-1", "--format=%s", picked) == "[agent] Already marked"


async def test_merge_needs_a_mainline_and_picks_relative_to_it(
    make_app: MakeApp, fake_github: FakeGitHub, repo: Path
) -> None:
    first = {"left": (FILE, b"one")}
    second = {"right": (FILE, b"two")}
    left, right = commit(repo, first), commit(repo, second)
    source = commit(repo, {**first, **second}, left, right)
    local = {"local": (FILE, b"ours")}
    head = commit(repo, local)
    serve(fake_github, repo, head, source)
    client = await make_app([READ_ALL, GIT_RULE])
    args = {**ARGS, "sha": source}
    assert "give mainline" in tool_error(await call_tool(client, "cherry_pick", args))
    invalid = await call_tool(client, "cherry_pick", {**args, "mainline": 3})
    assert "no parent 3" in tool_error(invalid)
    assert rev(repo, REF) == head
    result = await call_tool(client, "cherry_pick", {**args, "mainline": 2})
    assert result["structuredContent"]["sha"] == rev(repo, REF)
    assert files(repo, REF) == {**local, **first}
    assert sha_of(repo, "log", "-1", "--format=%P", REF) == head


async def test_approval_for_root_commit_and_empty_retry(
    make_app: MakeApp, fake_github: FakeGitHub, repo: Path
) -> None:
    head = commit(repo, {"local": (FILE, b"ours")})
    source = commit(repo, {"new": (FILE, b"theirs")})
    serve(fake_github, repo, head, source)
    args = {**ARGS, "sha": source}
    client = await make_app([READ_ALL, ELICIT_COMMIT], auth=True)
    path, state = await start_approval(client, "cherry_pick", args)
    async with client.get(path, headers=BROWSER) as page:
        assert f"cherry-pick {source} onto branch {BRANCH} in o/r" in await page.text()
    assert not fake_github.requests
    async with client.post(path, data={"approve": "on"}, headers=BROWSER):
        pass
    result = await retry(client, "cherry_pick", args, state)
    picked = result["structuredContent"]["sha"]
    assert files(repo, REF) == {"local": (FILE, b"ours"), "new": (FILE, b"theirs")}
    serve(fake_github, repo, picked, source)
    client = await make_app([READ_ALL, GIT_RULE])
    result = await call_tool(client, "cherry_pick", {**args, "branch": BRANCH})
    assert result["structuredContent"] == {
        "sha": picked,
        "url": f"https://github.com/o/r/tree/{BRANCH}",
        "branch": BRANCH,
    }
    assert sum(r[:2] == RECEIVE for r in fake_github.requests) == 1


async def test_cherry_pick_does_not_overwrite_a_moved_branch(
    make_app: MakeApp, fake_github: FakeGitHub, repo: Path
) -> None:
    head = commit(repo, {})
    source = commit(repo, {"new": (FILE, b"theirs")}, head)
    serve(fake_github, repo, head, source)
    newer = commit(repo, {"other": (FILE, b"newer")}, head)
    git(repo, "update-ref", REF, newer)
    client = await make_app([READ_ALL, GIT_RULE])
    result = await call_tool(client, "cherry_pick", {**ARGS, "sha": source})
    assert f"{BRANCH} has moved on from {head}" in tool_error(result)
    assert rev(repo, REF) == newer
    assert not any(r[:2] == RECEIVE for r in fake_github.requests)


@pytest.mark.parametrize(
    ("rules", "error"),
    [([READ_ALL], "git:commit not permitted"), ([GIT_RULE], "code:read not permitted")],
)
async def test_cherry_pick_requires_both_permissions(
    make_app: MakeApp, fake_github: FakeGitHub, rules: list[Rule], error: str
) -> None:
    client = await make_app(rules)
    result = await call_tool(client, "cherry_pick", {**ARGS, "sha": "a" * 40})
    assert error in tool_error(result)
    assert not fake_github.requests


@pytest.mark.parametrize("sha", ["HEAD~1", "--upload-pack=x", "../main", "a" * 39])
async def test_cherry_pick_only_accepts_a_full_sha(
    make_app: MakeApp, fake_github: FakeGitHub, sha: str
) -> None:
    client = await make_app([READ_ALL, GIT_RULE])
    result = await call_tool(client, "cherry_pick", {**ARGS, "sha": sha})
    assert "Invalid arguments" in tool_error(result)
    assert not fake_github.requests


@pytest.mark.parametrize("installed", [False, True], ids=["missing", "too-old"])
async def test_cherry_pick_requires_git_with_explicit_merge_base(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    installed: bool,
) -> None:
    if installed:
        program = tmp_path / "git"
        program.write_text("#!/bin/sh\necho 'git version 2.39.5'\n")
        program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    fake_github.add("GET", f"/repos/o/r/git/{REF}", branch_ref(BRANCH, "a" * 40))
    client = await make_app([READ_ALL, GIT_RULE])
    result = await call_tool(client, "cherry_pick", {**ARGS, "sha": "b" * 40})
    error = tool_error(result)
    assert "requires Git 2.40 or newer" in error
    assert ("2.39.5" if installed else "not found on PATH") in error
    assert not any(r[1].startswith("/o/r.git/") for r in fake_github.requests)
