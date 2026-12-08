"""Commits pushed as git does, to where GitHub's API cannot write.

git is the judge of them: the fake GitHub hands a push to the server git
comes with, which checks what it receives as GitHub does, and each test
reads the result back out of the repository that leaves.
"""

import base64
import os
import subprocess
from pathlib import Path

import pytest
from conftest import FakeGitHub, MakeApp, call_tool, tool_error
from test_git import GIT_RULE, add_git_routes, writes
from test_tools import READ_ALL, audit_entries
from yarl import URL

from gh_mcp.config import Constraints, Rule
from gh_mcp.github import web_url

FILE, EXECUTABLE, SYMLINK, SUBMODULE = "100644", "100755", "120000", "160000"
BRANCH = "fix/race"
REF = f"refs/heads/{BRANCH}"
# A contributor's fork: commits go to its branches as they are named.
RULES = [
    READ_ALL,
    Rule(
        actions=["git:commit"],
        repos=["o/r"],
        constraints=Constraints(message_prefix="[bot] "),
    ),
]
RECEIVE = ("POST", "/o/r.git/git-receive-pack")

# The branch as the contributor left it: path -> (mode, content).
Files = dict[str, tuple[str, bytes]]
BEFORE: Files = {
    "README.rst": (FILE, b"Read me\n"),
    "run.sh": (EXECUTABLE, b"#!/bin/sh\n"),
    "CHANGES/1.misc.rst": (SYMLINK, b"../README.rst"),
    "docs/only.rst": (FILE, b"docs\n"),
    "src/pkg/core.py": (FILE, b"one\ntwo\nthree\n"),
    "src/pkg/old.py": (FILE, b"old\n"),
    # Names git orders by more than their letters: a directory as though
    # "/" ended its name, a submodule as the file it is not.
    "lib/x.py": (FILE, b"x\n"),
    "lib-extra.txt": (FILE, b"extra\n"),
    "lib.txt": (FILE, b"lib\n"),
    "vendor": (SUBMODULE, b"1" * 40),
    "vendor.txt": (FILE, b"vendored\n"),
    "\u00e9t\u00e9/\u00fc.txt": (FILE, "\u00e9t\u00e9\n".encode()),
}


def git(
    cwd: Path, *args: str, stdin: bytes | None = None, index: Path | None = None
) -> bytes:
    """Run git in ``cwd``, set up as here whatever this machine's configuration.

    Returns what it prints; ``index`` is a file for it to stage what it is told in.
    """
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Con Tributor",
        "GIT_AUTHOR_EMAIL": "con@example.org",
        "GIT_COMMITTER_NAME": "Con Tributor",
        "GIT_COMMITTER_EMAIL": "con@example.org",
    }
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, input=stdin, capture_output=True, check=True
    )
    return done.stdout


def sha_of(cwd: Path, *args: str, stdin: bytes | None = None, index: Path | None = None) -> str:
    """The sha that git, run as by :func:`git`, prints."""
    return git(cwd, *args, stdin=stdin, index=index).decode().strip()


def rev(repo: Path, name: str) -> str:
    return sha_of(repo, "rev-parse", name)


def listed(repo: Path, tree: str, *options: str) -> list[tuple[str, str, str, str]]:
    """What git lists of a tree: the (mode, kind, sha, path) of each entry."""
    entries = []
    for entry in git(repo, "ls-tree", "-z", *options, tree).split(b"\0")[:-1]:
        meta, path = entry.split(b"\t")
        mode, kind, sha = meta.decode().split()
        entries.append((mode, kind, sha, path.decode()))
    return entries


def files(repo: Path, commit: str) -> Files:
    """What a commit holds: each path's mode and content (a submodule's, its sha)."""
    return {
        path: (mode, git(repo, "cat-file", "blob", sha) if kind == "blob" else sha.encode())
        for mode, kind, sha, path in listed(repo, commit, "-r")
    }


def publish(gh: FakeGitHub, repo: Path) -> str:
    """Have GitHub's API tell of the branch as ``repo`` has it: the commit it is at."""
    head = rev(repo, REF)
    gh.add("GET", f"/repos/o/r/git/{REF}", {"ref": REF, "object": {"sha": head}})
    root = rev(repo, f"{head}^{{tree}}")
    gh.add("GET", f"/repos/o/r/git/commits/{head}", {"tree": {"sha": root}})
    trees = [root]
    while trees:
        tree = trees.pop()
        entries = listed(repo, tree)
        gh.add(
            "GET",
            f"/repos/o/r/git/trees/{tree}",
            {
                "tree": [
                    {"path": path, "mode": mode, "type": kind, "sha": sha}
                    for mode, kind, sha, path in entries
                ]
            },
        )
        for _, kind, sha, _ in entries:
            if kind == "tree":
                trees.append(sha)
            elif kind == "blob":
                content = base64.b64encode(git(repo, "cat-file", "blob", sha)).decode()
                gh.add("GET", f"/repos/o/r/git/blobs/{sha}", {"content": content})
    return head


@pytest.fixture
def fork(tmp_path: Path, fake_github: FakeGitHub) -> Path:
    """The repository o/r, which the token's user may read but not push to as a whole.

    Its branch holds ``BEFORE``. The API tells of that, and of who the token's
    user is; git answers for the repository itself.
    """
    repo = tmp_path / "served" / "o" / "r.git"
    repo.mkdir(parents=True)
    git(repo, "init", "--quiet", "--bare")
    # As GitHub does: nothing malformed is let in.
    git(repo, "config", "receive.fsckObjects", "true")
    index = tmp_path / "index"
    for path, (mode, content) in BEFORE.items():
        sha = (
            content.decode()
            if mode == SUBMODULE
            else sha_of(repo, "hash-object", "-w", "--stdin", stdin=content)
        )
        entry = f"{mode},{sha},{path}"
        git(repo, "update-index", "--add", "--cacheinfo", entry, index=index)
    tree = sha_of(repo, "write-tree", index=index)
    git(repo, "update-ref", REF, sha_of(repo, "commit-tree", "-m", "Theirs", tree))

    fake_github.git_root = tmp_path / "served"
    fake_github.add(
        "GET",
        "/repos/o/r",
        {"permissions": {"admin": False, "push": False, "pull": True}},
    )
    fake_github.add(
        "GET", "/user", {"login": "sam", "id": 7, "name": "Sam <Bull>", "email": None}
    )
    publish(fake_github, repo)
    return repo


def commit_args(*edits: dict[str, object]) -> dict[str, object]:
    return {"repo": "o/r", "branch": BRANCH, "message": "Fix the race", "files": [*edits]}


# Enough for a pack to need several bytes for its size.
BIG = "0123456789abcdef\n" * 20_000


async def test_commit_pushed_where_api_cannot_write(
    make_app: MakeApp, fake_github: FakeGitHub, fork: Path
) -> None:
    head = rev(fork, REF)
    client = await make_app(RULES)
    result = await call_tool(
        client,
        "commit_files",
        commit_args(
            {"path": "src/pkg/core.py", "replacements": [{"old": "two", "new": "2"}]},
            {"path": "src/pkg/old.py"},
            {"path": "src/new/deep/mod.py", "content": "deep\n"},
            {"path": "run.sh", "content": "#!/bin/sh\necho\n"},
            {"path": "tool.py", "content": "#!/usr/bin/env python\n", "mode": EXECUTABLE},
            {"path": "CHANGES/1.misc.rst", "content": "Fixed.\n"},
            {"path": "docs/only.rst"},
            {"path": "lib/y.py", "content": "y\n"},
            {"path": "\u00e9t\u00e9/\u00fc.txt", "content": "\u00fc\n"},
            {"path": "big.txt", "content": BIG},
        ),
    )
    sha = result["structuredContent"]["sha"]
    assert result["structuredContent"] == {
        "sha": sha,
        "branch": BRANCH,
        "url": f"https://github.com/o/r/commit/{sha}",
    }

    # The branch is at the commit, which git finds nothing wrong with...
    assert rev(fork, REF) == sha
    git(fork, "fsck", "--strict", "--no-dangling")
    # ...made on top of the contributor's, by the token's user...
    described = git(fork, "log", "-1", "--format=%P%n%an <%ae>%n%cn <%ce>%n%B", sha)
    assert described.decode().strip().splitlines() == [
        head,
        "Sam Bull <7+sam@users.noreply.github.com>",
        "Sam Bull <7+sam@users.noreply.github.com>",
        "[bot] Fix the race",
    ]
    # ...and holding the edits, with all else as it was.
    kept = {
        path: entry
        for path, entry in BEFORE.items()
        if path not in {"src/pkg/old.py", "docs/only.rst"}
    }
    assert files(fork, sha) == {
        **kept,
        "src/pkg/core.py": (FILE, b"one\n2\nthree\n"),
        "src/new/deep/mod.py": (FILE, b"deep\n"),
        "run.sh": (EXECUTABLE, b"#!/bin/sh\necho\n"),
        "tool.py": (EXECUTABLE, b"#!/usr/bin/env python\n"),
        # No longer the symlink it was.
        "CHANGES/1.misc.rst": (FILE, b"Fixed.\n"),
        "lib/y.py": (FILE, b"y\n"),
        "\u00e9t\u00e9/\u00fc.txt": (FILE, "\u00fc\n".encode()),
        "big.txt": (FILE, BIG.encode()),
    }
    # Nor is the directory kept that they left with nothing in it.
    assert "docs" not in {path for *_, path in listed(fork, sha)}

    # Nothing was asked of the API that it would refuse, and git was given
    # the token as GitHub takes one from it.
    assert writes(fake_github) == [RECEIVE]
    pushed = next(r for r in fake_github.requests if r[:2] == RECEIVE)
    credentials = base64.b64encode(b"x-access-token:test-pat").decode()
    assert pushed[4]["Authorization"] == f"Basic {credentials}"


async def test_push_refused_by_git_says_why(
    make_app: MakeApp, fake_github: FakeGitHub, fork: Path, audit_path: Path
) -> None:
    head = rev(fork, REF)
    hook = fork / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'GH006: Protected branch update failed.' >&2\nexit 1\n")
    hook.chmod(0o755)
    client = await make_app(RULES)
    result = await call_tool(
        client, "commit_files", commit_args({"path": "README.rst", "content": "Mine\n"})
    )
    assert tool_error(result) == (
        f"GitHub refused the push to {BRANCH} of o/r: pre-receive hook declined;"
        " GH006: Protected branch update failed."
    )
    assert rev(fork, REF) == head
    (entry,) = audit_entries(audit_path)
    assert entry["decision"] == "error"


async def test_push_without_leave_explains_whose_it_takes(
    make_app: MakeApp, fake_github: FakeGitHub, fork: Path
) -> None:
    # As GitHub answers one it lets push to no branch of the repository.
    fake_github.git_root = None
    fake_github.add(
        "GET", "/o/r.git/info/refs", "Permission to o/r.git denied to sam.", status=403
    )
    client = await make_app(RULES)
    result = await call_tool(
        client, "commit_files", commit_args({"path": "README.rst", "content": "Mine\n"})
    )
    error = tool_error(result)
    assert "Permission to o/r.git denied to sam." in error
    assert "whose author allows edits by maintainers" in error
    assert not writes(fake_github)


async def test_branch_moved_since_read_is_left_alone(
    make_app: MakeApp, fake_github: FakeGitHub, fork: Path
) -> None:
    head = rev(fork, REF)
    theirs = sha_of(fork, "commit-tree", "-p", head, "-m", "More", f"{head}^{{tree}}")
    git(fork, "update-ref", REF, theirs)
    client = await make_app(RULES)
    result = await call_tool(
        client, "commit_files", commit_args({"path": "README.rst", "content": "Mine\n"})
    )
    assert f"{BRANCH} has moved on from {head}" in tool_error(result)
    assert rev(fork, REF) == theirs
    assert not writes(fake_github)


async def test_directory_github_lists_short_is_not_rebuilt(
    make_app: MakeApp, fake_github: FakeGitHub, fork: Path
) -> None:
    """Whatever a listing lacked would be gone from the commit built on it."""
    head = rev(fork, REF)
    route = ("GET", f"/repos/o/r/git/trees/{rev(fork, f'{head}:src')}")
    status, listing, headers = fake_github.routes[route]
    assert isinstance(listing, dict)
    fake_github.routes[route] = (status, {"tree": listing["tree"][1:]}, headers)
    client = await make_app(RULES)
    result = await call_tool(
        client, "commit_files", commit_args({"path": "src/pkg/core.py", "content": "x\n"})
    )
    assert "GitHub does not list src/ as git holds it" in tool_error(result)
    assert not writes(fake_github)


@pytest.mark.parametrize(
    ("edits", "error"),
    [
        ([{"path": "src/nope.py"}], "There is no file src/nope.py to delete"),
        # Either would take with it whatever the directory holds.
        ([{"path": "src/pkg", "content": "x"}], "src/pkg is a directory, not a file"),
        ([{"path": "src/pkg"}], "src/pkg is a directory, not a file"),
        (
            [{"path": "new", "content": "x"}, {"path": "new/y", "content": "y"}],
            "new cannot be both a file and a directory",
        ),
        (
            [{"path": "run.sh"}, {"path": "run.sh/x", "content": "x"}],
            "run.sh cannot be both a file and a directory",
        ),
        ([{"path": "run.sh/x", "content": "x"}], "run.sh is a file, not a directory"),
        (
            [{"path": "d/" * 201 + "f", "content": "x"}],
            "A file over 200 directories deep cannot be committed here",
        ),
        ([{"path": "src//x", "content": "x"}], "'src//x' is no path for a file to be at"),
        ([{"path": "src/../x", "content": "x"}], "'src/../x' is no path for a file to be at"),
    ],
)
async def test_edits_no_tree_can_hold_are_not_pushed(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    fork: Path,
    edits: list[dict[str, object]],
    error: str,
) -> None:
    head = rev(fork, REF)
    client = await make_app(RULES)
    result = await call_tool(client, "commit_files", commit_args(*edits))
    assert error in tool_error(result)
    assert rev(fork, REF) == head
    assert not writes(fake_github)


async def test_commit_is_under_the_public_email_of_a_user_with_one(
    make_app: MakeApp, fake_github: FakeGitHub, fork: Path
) -> None:
    fake_github.add(
        "GET", "/user", {"login": "sam", "id": 7, "name": None, "email": "s@example.org"}
    )
    client = await make_app(RULES)
    result = await call_tool(
        client, "commit_files", commit_args({"path": "README.rst", "content": "Mine\n"})
    )
    sha = result["structuredContent"]["sha"]
    author = git(fork, "log", "-1", "--format=%an <%ae>", sha).decode().strip()
    assert author == "sam <s@example.org>"


def line(content: bytes) -> bytes:
    """A line of git's protocol: ``content`` after its length, which counts itself."""
    return b"%04x" % (len(content) + 4) + content


def answered(*report: str, said: str = "") -> bytes:
    """A push answered with ``report``, in the form github.com gives its answers."""
    lines = b"".join(line(f"{status}\n".encode()) for status in report) + b"0000"
    half = len(lines) // 2
    return (
        # Where the pack ended: a byte, among what it says, that is no text.
        line(b"\x02\x00")
        + (line(b"\x02" + said.encode()) if said else b"")
        + line(b"\x01" + lines[:half])
        + line(b"\x01" + lines[half:])
        + b"0000"
    )


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (answered("unpack ok", f"ok {REF}"), None),
        (
            answered(
                "unpack ok",
                f"ng {REF} protected branch hook declined",
                said="GH006: Protected branch update failed.\n",
            ),
            (
                f"GitHub refused the push to {BRANCH} of o/r: protected branch hook"
                " declined; GH006: Protected branch update failed."
            ),
        ),
        # Cut off before it reports anything.
        (
            line(b"\x02\x00") + b"0005",
            (
                f"GitHub did not report whether it took the push to {BRANCH} of o/r."
                " It may have been made all the same, so check before retrying."
                " It said: nothing"
            ),
        ),
    ],
)
async def test_push_answered_as_github_answers(
    make_app: MakeApp,
    fake_github: FakeGitHub,
    fork: Path,
    answer: bytes,
    error: str | None,
) -> None:
    can = (
        "report-status report-status-v2 delete-refs side-band-64k ofs-delta atomic"
        " object-format=sha1 quiet agent=github/spokes-receive-pack-x"
    )
    advertisement = (
        line(b"# service=git-receive-pack\n")
        + b"0000"
        + line(f"{rev(fork, REF)} {REF}\0{can}\n".encode())
        # What a fork may borrow of the repository it is a fork of.
        + line(b"2" * 40 + b" .have\n")
        + b"0000"
    )
    fake_github.git_root = None
    fake_github.add("GET", "/o/r.git/info/refs", advertisement.decode())
    fake_github.add("POST", "/o/r.git/git-receive-pack", answer.decode())
    client = await make_app(RULES)
    result = await call_tool(
        client, "commit_files", commit_args({"path": "README.rst", "content": "Mine\n"})
    )
    if error is None:
        assert result["structuredContent"]["branch"] == BRANCH
    else:
        assert tool_error(result) == error
    assert writes(fake_github) == [RECEIVE]


@pytest.mark.parametrize(
    "repository",
    [
        # What GitHub tells a caller it does not know for a user...
        {},
        # ...and an app's token, of a repository that it can write to.
        {"permissions": {"admin": False, "push": False, "pull": False}},
    ],
)
async def test_api_is_asked_unless_github_says_the_user_only_reads(
    make_app: MakeApp, fake_github: FakeGitHub, repository: dict[str, object]
) -> None:
    add_git_routes(fake_github)
    fake_github.add("GET", "/repos/o/r", repository)
    client = await make_app([GIT_RULE])
    result = await call_tool(
        client,
        "commit_files",
        {"repo": "o/r", "branch": "fix", "message": "m", "files": [{"path": "a", "content": "b"}]},
    )
    assert result["structuredContent"]["sha"] == "commit555"
    assert writes(fake_github)[-1] == ("PATCH", "/repos/o/r/git/refs/heads/agent/fix")


@pytest.mark.parametrize(
    ("api_url", "web"),
    [
        ("https://api.github.com", "https://github.com"),
        ("https://api.octo.ghe.com", "https://octo.ghe.com"),
        # GitHub Enterprise Server has its API under a path of its one host.
        ("https://github.example.org/api/v3", "https://github.example.org"),
    ],
)
def test_pushes_go_to_the_web_host_of_the_api(api_url: str, web: str) -> None:
    assert web_url(api_url) == URL(web)
