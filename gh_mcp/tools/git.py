"""Git tools: branches, commits, cherry-picks, merges and the Actions lockfile.

Written via the Git Data API or by a push.
"""

import base64
import time
from collections.abc import Collection, Mapping, Sequence
from typing import Annotated, Final, Literal, NotRequired, TypedDict

from aiohttp import ClientSession
from aiohttp_mcp_server import Doc, MCPRequest, ToolError
from pydantic import Field

from ..config import Constraints
from ..github import GitHubError, git_identity
from ..lock import ENGINE, Finding, reads
from ..merge import PickResolution, merged_mode, pick
from ..policy import apply_prefix
from ..push import (
    BLOB,
    COMMIT,
    TREE,
    Objects,
    commit_object,
    object_sha,
    send,
    store,
    tree_object,
)
from ._base import GATE, Branch, Gate, Repo

# GitHub lists at most this many of a comparison's changed files.
_COMPARE_LIMIT: Final = 300
_DIRECTORY: Final = "040000"
_SUBMODULE: Final = "160000"
_REGULAR: Final = frozenset({"100644", "100755"})
# What locking a branch's actions copies of it. Far more than workflows and
# the actions kept beside them come to, and as much as one call is to fetch.
_LOCK_FILES: Final = 200
_LOCK_FILE_BYTES: Final = 1024 * 1024
# The most directories deep a file can be for a push to commit it, as each is
# a step further into rebuilding its tree: far more than files are kept in.
_MAX_DEPTH: Final = 200

# A file's (mode, sha) in a tree.
_Entry = tuple[str, str]
# The entries, by name, of the directories read of a tree, by directory path:
# "" for the root, the others ending in "/".
_Listings = dict[str, dict[str, _Entry]]


class GitRef(TypedDict):
    """A branch tip: the branch name, its commit sha, and a browse URL."""

    branch: str
    sha: str
    url: str


class Locked(GitRef):
    """A branch with the actions its workflows use locked."""

    # The files the commit changed: none, if the lockfile was up to date already.
    changed: list[str]
    # What gh-actions-lock reports of the workflows, none of it an error.
    findings: list[Finding]


class Replacement(TypedDict):
    """One change to a file's text: ``old``, found there exactly once, becomes ``new``.

    ``old`` has to match the text exactly, whitespace included, and take in
    enough of what surrounds it to be found only once. Replacements are made
    in order, each in the text the ones before it left.
    """

    old: str
    new: str


class FileEdit(TypedDict):
    path: str
    # The file's whole content. Omit it and replacements to delete the file.
    content: NotRequired[str]
    # Instead of content: the changes to make in the text the file has.
    replacements: NotRequired[list[Replacement]]
    # Omit to keep an existing file's mode (new files become "100644").
    mode: NotRequired[Literal["100644", "100755"]]


class Resolution(TypedDict):
    """How one conflicting file is settled.

    Give its merged ``content``, or ``take`` it as one of the branches has
    it (removing it if that branch has no such file): "branch" is the one
    merged into, "from_branch" the one merged in.
    """

    path: str
    content: NotRequired[str]
    take: NotRequired[Literal["branch", "from_branch"]]


def _prefixed(branch: str, constraints: Constraints) -> str:
    """``branch`` as the matched rule's constraints have it named."""
    return apply_prefix(branch, constraints.get("branch_prefix", ""))


async def _branch_head(gh: ClientSession, repo: str, branch: str) -> str:
    """The sha of the commit ``branch`` is at."""
    ref = f"refs/heads/{branch}"
    # Not GitHub's lookup of a single ref (git/ref/...), which can 404
    # for every branch of an advisory's temporary private fork.
    async with gh.get(f"/repos/{repo}/git/refs/heads/{branch}") as resp:
        found = await resp.json()
    for candidate in found if isinstance(found, list) else (found,):
        if candidate["ref"] == ref:
            sha: str = candidate["object"]["sha"]
            return sha
    raise ToolError(f"{repo} has no branch {branch}")


async def create_branch(
    ctx: MCPRequest, repo: Repo, branch: Branch, from_branch: Branch | None = None
) -> GitRef:
    """Create a branch from another branch's head (default branch if omitted)."""
    gate = ctx.http.app[GATE]
    async with gate.write(ctx, "create_branch", "git:branch", repo) as write:
        branch = _prefixed(branch, write.constraints)
        if from_branch is None:
            async with gate.gh.get(f"/repos/{repo}") as resp:
                from_branch = (await resp.json())["default_branch"]
        sha = await _branch_head(gate.gh, repo, from_branch)
        payload = {"ref": f"refs/heads/{branch}", "sha": sha}
        async with gate.gh.post(f"/repos/{repo}/git/refs", json=payload) as resp:
            await resp.json()
        write.url = f"https://github.com/{repo}/tree/{branch}"
    return {"branch": branch, "sha": sha, "url": write.url}


async def _tree_entries(
    gh: ClientSession, repo: str, root: str, paths: Sequence[str]
) -> tuple[dict[str, _Entry], _Listings]:
    """The entry of each path that is a file in the tree ``root``.

    Walks one directory listing per level (cached per directory), never a
    recursive dump, which can truncate on large repositories. Those listings
    are returned too: every directory the tree has on the way to a path.
    """
    listings: _Listings = {}

    async def list_dir(prefix: str, sha: str) -> dict[str, _Entry]:
        if (entries := listings.get(prefix)) is None:
            async with gh.get(f"/repos/{repo}/git/trees/{sha}") as resp:
                tree = (await resp.json())["tree"]
            entries = {e["path"]: (e["mode"], e["sha"]) for e in tree}
            listings[prefix] = entries
        return entries

    found: dict[str, _Entry] = {}
    for path in paths:
        prefix, sha = "", root
        *dirs, name = path.split("/")
        for part in dirs:
            entry = (await list_dir(prefix, sha)).get(part)
            if entry is None or entry[0] != _DIRECTORY:
                break  # No such directory: a new file.
            prefix, sha = f"{prefix}{part}/", entry[1]
        else:
            entry = (await list_dir(prefix, sha)).get(name)
            if entry is not None and entry[0] != _DIRECTORY:
                found[path] = entry
    return found, listings


def _differ_elsewhere(paths: Collection[str], before: _Listings, after: _Listings) -> bool:
    """Whether two trees differ anywhere but at ``paths``.

    Going by their listings on the way to those paths: any other difference
    shows there as a differing entry that is neither one of the paths nor a
    directory leading to one.
    """
    for prefix in before.keys() | after.keys():
        old, new = before.get(prefix, {}), after.get(prefix, {})
        for name in old.keys() | new.keys():
            if old.get(name) == new.get(name):
                continue
            path = prefix + name
            for entry, listings in ((old.get(name), before), (new.get(name), after)):
                if entry is None:
                    continue
                if entry[0] == _DIRECTORY:
                    if f"{path}/" not in listings:
                        return True
                elif path not in paths:
                    return True
    return False


def _obstructed(path: str, listings: _Listings) -> bool:
    """Whether a tree, going by its listings, has something in a file's way.

    That is a directory at ``path``, or a file where one of the path's
    directories would be: a file written there displaces what that holds.
    """
    prefix = ""
    *directories, name = path.split("/")
    for part in directories:
        entry = listings[prefix].get(part)
        if entry is None:
            return False  # Nothing there at all.
        if entry[0] != _DIRECTORY:
            return True
        prefix = f"{prefix}{part}/"
    entry = listings[prefix].get(name)
    return entry is not None and entry[0] == _DIRECTORY


async def _blob(gh: ClientSession, repo: str, sha: str) -> bytes:
    """The content of the blob ``sha``."""
    async with gh.get(f"/repos/{repo}/git/blobs/{sha}") as resp:
        content: str = (await resp.json())["content"]
    return base64.b64decode(content)


async def _replaced(
    gh: ClientSession, repo: str, branch: str, file: FileEdit, entry: _Entry | None
) -> FileEdit:
    """``file`` as an edit giving its whole content: what its replacements leave.

    They are made in the text of ``entry``, the file as ``branch`` has it.
    """
    path = file["path"]
    if entry is None or entry[0] not in _REGULAR:
        raise ToolError(f"{branch} has no regular file {path} to make replacements in")
    try:
        text = (await _blob(gh, repo, entry[1])).decode()
    except UnicodeDecodeError:
        raise ToolError(f"{path} is not valid UTF-8 text") from None
    for number, replacement in enumerate(file["replacements"], start=1):
        old = replacement["old"]
        start = text.find(old)
        if start == -1:
            after = " (once those before it are made)" if number > 1 else ""
            # Easily missed in a file as read, and the same text otherwise.
            if old.replace("\n", "\r\n") in text:
                advice = "the file's lines end with \\r\\n, as they have to in old and new"
            else:
                advice = "it has to match exactly, whitespace included"
            raise ToolError(
                f"The old text of replacement {number} is not in {path} on {branch}"
                f"{after}: {advice}"
            )
        # Looked for from the next character on, as occurrences may overlap.
        if text.find(old, start + 1) != -1:
            raise ToolError(
                f"The old text of replacement {number} is in {path} more than once:"
                " extend it with the text around it until it is there only once"
            )
        text = text[:start] + replacement["new"] + text[start + len(old) :]
    return {**file, "content": text}


def _mode(file: FileEdit, modes: Mapping[str, str | None]) -> str:
    """The mode ``file`` is written with.

    ``modes`` gives the current mode of the files that have one; an edit
    keeps an executable executable unless it sets a mode itself.
    """
    default = "100755" if modes.get(file["path"]) == "100755" else "100644"
    return file.get("mode", default)


async def _blob_entries(
    gh: ClientSession,
    repo: str,
    files: Sequence[FileEdit],
    modes: Mapping[str, str | None],
) -> list[dict[str, object]]:
    """Tree entries applying ``files``, uploading the content of each.

    ``modes`` is as for :func:`_mode`.
    """
    entries: list[dict[str, object]] = []
    for file in files:
        sha = None
        if (content := file.get("content")) is not None:
            blob = {"content": content, "encoding": "utf-8"}
            async with gh.post(f"/repos/{repo}/git/blobs", json=blob) as resp:
                sha = (await resp.json())["sha"]
        entries.append(
            {
                "path": file["path"],
                "mode": _mode(file, modes),
                "type": "blob",
                "sha": sha,
            }
        )
    return entries


async def _write_tree(
    gh: ClientSession, repo: str, base: str, entries: list[dict[str, object]]
) -> str:
    """The sha of the tree ``base`` with ``entries`` applied to it."""
    if not entries:
        return base  # Nothing to change, which GitHub would reject.
    payload = {"base_tree": base, "tree": entries}
    async with gh.post(f"/repos/{repo}/git/trees", json=payload) as resp:
        sha: str = (await resp.json())["sha"]
    return sha


async def _commit(
    gh: ClientSession, repo: str, branch: str, message: str, tree: str, parents: list[str]
) -> tuple[str, str]:
    """Commit ``tree`` onto ``branch``: the new commit's sha and URL."""
    commit = {"message": message, "tree": tree, "parents": parents}
    async with gh.post(f"/repos/{repo}/git/commits", json=commit) as resp:
        data = await resp.json()
    # Never forced: GitHub refuses unless the commit descends from the
    # branch's current head.
    async with gh.patch(
        f"/repos/{repo}/git/refs/heads/{branch}", json={"sha": data["sha"]}
    ) as resp:
        await resp.json()
    return data["sha"], data["html_url"]


async def _writable(gh: ClientSession, repo: str) -> bool:
    """Whether GitHub's API will create git objects in ``repo`` for the token's user.

    That takes leave to push to the repository as a whole. Where GitHub says
    they may only read it, a pull request's author may still let them push
    to its branch.
    """
    async with gh.get(f"/repos/{repo}") as resp:
        permissions = (await resp.json()).get("permissions") or {}
    # Only a user is told what they may do. Another caller is told nothing, or
    # (an app's token) that it may do nothing, whatever it can: for those the
    # API is to give the answer.
    reads = permissions.get("pull") is True
    return not (reads and permissions.get("push") is False)


def _rebuilt(
    listings: _Listings,
    changes: Mapping[str, _Entry | None],
    objects: Objects,
    prefix: str,
    sha: str | None,
) -> str | None:
    """The tree a directory becomes with ``changes`` made in it, added to ``objects``.

    The directory is the one at ``prefix``: the tree ``sha`` listed there in
    ``listings``, or ``None`` for one yet to be. The changes are to the files
    at those paths in it: an entry to put there, or ``None`` to remove one.
    Returns the new tree's sha, or ``None`` if that leaves the directory empty.
    """
    entries = {} if sha is None else dict(listings[prefix])
    # The tree is rebuilt from GitHub's listing, which has to be all of it and
    # just as git holds it: whatever is not would be lost to the commit.
    if sha is not None and object_sha(TREE, tree_object(entries)) != sha:
        raise ToolError(
            f"Cannot commit: GitHub does not list {prefix or 'the top directory'}"
            " as git holds it"
        )
    files: dict[str, _Entry | None] = {}
    inside: dict[str, dict[str, _Entry | None]] = {}
    for path, entry in changes.items():
        name, below, _ = path.removeprefix(prefix).partition("/")
        if below:
            inside.setdefault(name, {})[path] = entry
        else:
            files[name] = entry
    for name, entry in files.items():
        current = entries.get(name)
        if name in inside:
            raise ToolError(
                f"{prefix}{name} cannot be both a file and a directory: change"
                " the one, then the other in a commit after it"
            )
        if current is not None and current[0] == _DIRECTORY:
            raise ToolError(f"{prefix}{name} is a directory, not a file")
        if entry is not None:
            entries[name] = entry
        elif current is None:
            raise ToolError(f"There is no file {prefix}{name} to delete")
        else:
            del entries[name]
    for name, within in inside.items():
        current = entries.get(name)
        if current is not None and current[0] != _DIRECTORY:
            raise ToolError(f"{prefix}{name} is a file, not a directory")
        made = _rebuilt(
            listings, within, objects, f"{prefix}{name}/", current and current[1]
        )
        if made is None:
            entries.pop(name, None)
        else:
            entries[name] = (_DIRECTORY, made)
    return store(objects, TREE, tree_object(entries)) if entries else None


async def _push_edits(
    gate: Gate,
    repo: str,
    branch: str,
    message: str,
    head: str,
    base_tree: str,
    edits: Sequence[FileEdit],
    modes: Mapping[str, str | None],
) -> tuple[str, str]:
    """Commit ``edits`` onto ``branch`` by a push: the new commit's sha and URL.

    As :func:`_commit_edits` does, with the commit and what is new of its
    tree built here: for a repository the token's user may not push to as a
    whole, but may to this branch of it.
    """
    objects: Objects = {}
    changes: dict[str, _Entry | None] = {}
    for file in edits:
        path = file["path"]
        parts = path.split("/")
        if "\0" in path or not {"", ".", ".."}.isdisjoint(parts):
            raise ToolError(f"{path!r} is no path for a file to be at")
        if len(parts) - 1 > _MAX_DEPTH:
            raise ToolError(
                f"A file over {_MAX_DEPTH} directories deep cannot be committed here"
            )
        content = file.get("content")
        changes[path] = (
            None
            if content is None
            else (_mode(file, modes), store(objects, BLOB, content.encode()))
        )
    _, listings = await _tree_entries(gate.gh, repo, base_tree, list(changes))
    # Should nothing be left at all, that is a tree to git like any other.
    tree = _rebuilt(listings, changes, objects, "", base_tree) or store(
        objects, TREE, b""
    )
    name, email = await git_identity(gate.gh)
    commit = commit_object(tree, [head], f"{name} <{email}>", int(time.time()), message)
    sha = store(objects, COMMIT, commit)
    try:
        await send(gate.git, repo, branch, head, sha, objects)
    except GitHubError as exc:
        if exc.status != 403:
            raise
        raise ToolError(
            f"{exc} The token's user may not push to {repo} itself: only to the"
            " branch of a pull request from it whose author allows edits by"
            " maintainers."
        ) from None
    return sha, f"https://github.com/{repo}/commit/{sha}"


async def _commit_edits(
    gate: Gate,
    repo: str,
    branch: str,
    message: str,
    head: str,
    base_tree: str,
    edits: Sequence[FileEdit],
    modes: Mapping[str, str | None],
) -> tuple[str, str]:
    """Commit ``edits`` onto ``branch``: the new commit's sha and URL.

    ``head`` is the commit the branch is at, ``base_tree`` that one's tree.
    Each edit gives its file's whole content, or none to delete the file;
    ``modes`` is as for :func:`_mode`.
    """
    if not await _writable(gate.gh, repo):
        return await _push_edits(
            gate, repo, branch, message, head, base_tree, edits, modes
        )
    entries = await _blob_entries(gate.gh, repo, edits, modes)
    tree = await _write_tree(gate.gh, repo, base_tree, entries)
    return await _commit(gate.gh, repo, branch, message, tree, [head])


async def commit_files(
    ctx: MCPRequest,
    repo: Repo,
    branch: Branch,
    message: Annotated[str, Doc("One line summary of changes")],
    files: Annotated[list[FileEdit], Field(min_length=1)],
) -> GitRef:
    """Create a commit on a branch.

    Each entry writes the file at ``path``: give its whole ``content``, or
    the ``replacements`` to make in the text it has on the branch (to change
    part of a large file without resending it), or neither to delete the
    file. Existing files keep their current mode unless ``mode`` is set,
    new files are created as "100644".
    """
    gate = ctx.http.app[GATE]
    listed: set[str] = set()
    for file in files:
        path = file["path"]
        if "content" in file and "replacements" in file:
            raise ToolError(f"{path} needs either content or replacements, not both")
        if path in listed:
            raise ToolError(
                f"{path} is listed more than once: give all its changes in one entry"
            )
        listed.add(path)
    if any("replacements" in file for file in files):
        # Whether they can be made tells the caller something of what the files hold.
        gate.check(ctx, "commit_files", "code:read", repo)

    async with gate.write(
        ctx,
        "commit_files",
        "git:commit",
        repo,
        detail=lambda constraints: f"commit to branch {_prefixed(branch, constraints)}",
    ) as write:
        branch = _prefixed(branch, write.constraints)
        message = apply_prefix(message, write.constraints.get("message_prefix", ""))

        head = await _branch_head(gate.gh, repo, branch)
        async with gate.gh.get(f"/repos/{repo}/git/commits/{head}") as resp:
            base_tree = (await resp.json())["tree"]["sha"]

        lookups = [
            f["path"]
            for f in files
            if "replacements" in f or ("content" in f and "mode" not in f)
        ]
        current, _ = await _tree_entries(gate.gh, repo, base_tree, lookups)
        edits = [
            await _replaced(gate.gh, repo, branch, f, current.get(f["path"]))
            if "replacements" in f
            else f
            for f in files
        ]
        modes = {path: mode for path, (mode, _) in current.items()}
        sha, write.url = await _commit_edits(
            gate, repo, branch, message, head, base_tree, edits, modes
        )
    return {"sha": sha, "branch": branch, "url": write.url}


async def cherry_pick(
    ctx: MCPRequest,
    repo: Repo,
    branch: Branch,
    sha: Annotated[
        str, Doc("Full SHA of the commit to pick"), Field(pattern=r"^[a-fA-F0-9]{40}$")
    ],
    mainline: Annotated[
        int | None, Field(ge=1), Doc("For a merge commit, which parent to diff against (1-based)")
    ] = None,
    resolutions: Annotated[
        list[PickResolution] | None,
        Doc("Only after a conflict: settle each file with content or take 'branch' or 'commit'"),
    ] = None,
) -> GitRef:
    """Cherry-pick one commit in this repository onto an existing branch.

    Keeps the original author, date and message, recording the source SHA as
    with git cherry-pick -x. An empty pick returns the unchanged branch tip.
    On conflict nothing is pushed: call again with resolutions for each file.
    """
    gate = ctx.http.app[GATE]
    gate.check(ctx, "cherry_pick", "code:read", repo)
    sha = sha.lower()
    relative = f" relative to parent {mainline}" if mainline is not None else ""
    async with gate.write(
        ctx,
        "cherry_pick",
        "git:commit",
        repo,
        detail=lambda constraints: (
            f"cherry-pick {sha}{relative} onto branch {_prefixed(branch, constraints)}"
            + (" with conflict resolutions" if resolutions else "")
        ),
    ) as write:
        branch = _prefixed(branch, write.constraints)
        head = await _branch_head(gate.gh, repo, branch)
        picked = await pick(
            gate.gh,
            gate.git_url / f"{repo}.git",
            gate.git.headers["Authorization"],
            head,
            sha,
            mainline=mainline,
            resolutions=resolutions or (),
            message_prefix=write.constraints.get("message_prefix", ""),
        )
        if picked is None:
            sha, write.url = head, f"https://github.com/{repo}/tree/{branch}"
        else:
            sha, pack = picked
            await send(gate.git, repo, branch, head, sha, pack)
            write.url = f"https://github.com/{repo}/commit/{sha}"
    return {"sha": sha, "branch": branch, "url": write.url}


def _existing(path: str, entry: _Entry | None) -> dict[str, object]:
    """The tree entry putting ``entry`` at ``path``, or removing it if ``None``."""
    if entry is None:
        return {"path": path, "mode": "100644", "type": "blob", "sha": None}
    mode, sha = entry
    kind = "commit" if mode == _SUBMODULE else "blob"
    return {"path": path, "mode": mode, "type": kind, "sha": sha}


async def _github_merge(
    gh: ClientSession, repo: str, branch: str, source: str, message: str
) -> tuple[str, str] | None:
    """Have GitHub merge ``source`` into ``branch``: the commit's sha and URL.

    ``None`` if GitHub made no commit, either because the branch already
    contains ``source`` or because the two conflict.
    """
    payload = {"base": branch, "head": source, "commit_message": message}
    try:
        async with gh.post(f"/repos/{repo}/merges", json=payload) as resp:
            if resp.status == 204:
                return None
            data = await resp.json()
    except GitHubError as exc:
        if exc.status != 409:
            raise
        return None
    return data["sha"], data["html_url"]


async def _build_merge(
    gh: ClientSession,
    repo: str,
    branch: str,
    source: str,
    message: str,
    resolutions: Sequence[Resolution],
) -> tuple[str, str]:
    """Merge ``source`` into ``branch`` with a merge commit built here.

    A three-way merge of whole files: starting from ``source``'s tree, each
    file only the branch has changed since their merge base takes the
    branch's version. A file both changed, differently, is a conflict for
    ``resolutions`` to settle. Returns the branch's resulting sha and URL.
    """
    head = await _branch_head(gh, repo, branch)
    # ``source...head`` is the branch's side: its changes since the merge base.
    async with gh.get(
        f"/repos/{repo}/compare/{source}...{head}", params={"per_page": "1"}
    ) as resp:
        comparison = await resp.json()
    if comparison["behind_by"] == 0:
        # Nothing to merge: the branch already contains source.
        return head, f"https://github.com/{repo}/tree/{branch}"
    changed = comparison.get("files", [])
    if len(changed) >= _COMPARE_LIMIT:
        raise ToolError(
            f"{branch} has changed too many files to merge here:"
            f" GitHub lists only the first {_COMPARE_LIMIT}"
        )
    theirs_commit = comparison["base_commit"]
    base_commit = comparison["merge_base_commit"]
    base_tree = base_commit["commit"]["tree"]["sha"]
    theirs_tree = theirs_commit["commit"]["tree"]["sha"]
    async with gh.get(f"/repos/{repo}/git/commits/{head}") as resp:
        ours_tree = (await resp.json())["tree"]["sha"]

    # A rename is one change covering both of its paths; no path is in two.
    changes = [
        [f["filename"], f["previous_filename"]]
        if f["status"] == "renamed"
        else [f["filename"]]
        for f in changed
    ]
    paths = [path for change in changes for path in change]
    base, base_dirs = await _tree_entries(gh, repo, base_tree, paths)
    ours, ours_dirs = await _tree_entries(gh, repo, ours_tree, paths)
    # The merge relies on that list being complete, as a change missing from
    # it would be silently undone: the two trees may differ at those paths
    # alone.
    if base_tree != ours_tree and (
        not paths or _differ_elsewhere(set(paths), base_dirs, ours_dirs)
    ):
        raise ToolError(
            f"Cannot merge here: GitHub's list of the files {branch} has changed"
            " is incomplete"
        )
    theirs, their_dirs = await _tree_entries(gh, repo, theirs_tree, paths)

    kept: list[str] = []
    conflicts: list[str] = []
    for change in changes:
        # Where the branch's version is not what source has anyway...
        mine = [p for p in change if ours.get(p) not in (base.get(p), theirs.get(p))]
        # ...which stands, unless source has changed any of that too.
        if all(theirs.get(p) == base.get(p) for p in mine):
            kept += mine
        else:
            conflicts += mine
    # Nor may anything else of source's be lost: a file of the branch's put
    # where source has a directory, or under what source has as a file, would
    # displace that.
    if clashing := [
        p for p in (*kept, *conflicts) if p in ours and _obstructed(p, their_dirs)
    ]:
        raise ToolError(
            f"Cannot merge here: where {branch} has the file {', '.join(clashing)},"
            f" {source} has a directory, or a file further up the path. Rename or"
            f" delete it on {branch} first."
        )

    settled = {r["path"]: r for r in resolutions}
    if unsettled := [p for p in conflicts if p not in settled]:
        # Worth knowing when settling one: a side may have no such file.
        sides = ((branch, ours), (source, theirs))
        listed = []
        for path in unsettled:
            lacking = [name for name, side in sides if path not in side]
            listed.append(f"{path} (not in {lacking[0]})" if lacking else path)
        raise ToolError(
            f"Merge conflict: {branch} and {source} both changed"
            f" {', '.join(listed)}. Call again with resolutions settling each:"
            " its merged content, or which branch's version to take. To read the"
            f" versions, use get_file with ref {head} ({branch}),"
            f" {theirs_commit['sha']} ({source}) or {base_commit['sha']}"
            " (their merge base)."
        )
    if stray := [p for p in settled if p not in conflicts]:
        raise ToolError(
            f"Not in conflict: {', '.join(stray)}. Resolutions only settle"
            " conflicting files; change others with commit_files."
        )

    edits: list[FileEdit] = []
    modes: dict[str, str | None] = {}
    for path, resolution in settled.items():
        if "content" in resolution:
            edits.append({"path": path, "content": resolution["content"]})
            modes[path] = merged_mode(base.get(path), ours.get(path), theirs.get(path))
        elif resolution["take"] == "branch":
            kept.append(path)
    entries = [_existing(p, ours.get(p)) for p in kept]
    entries += await _blob_entries(gh, repo, edits, modes)
    tree = await _write_tree(gh, repo, theirs_tree, entries)
    return await _commit(gh, repo, branch, message, tree, [head, theirs_commit["sha"]])


async def merge_branch(
    ctx: MCPRequest,
    repo: Repo,
    branch: Branch,
    from_branch: Branch | None = None,
    resolutions: Annotated[
        list[Resolution] | None,
        Doc("Only after a merge conflict: how to settle each conflicting file"),
    ] = None,
) -> GitRef:
    """Merge another branch into a branch, e.g. to update a pull request from its base.

    Merges ``from_branch`` (default branch if omitted) into ``branch``. If
    the two conflict, the error lists the conflicting files: call again
    with ``resolutions`` settling each of them.
    """
    gate = ctx.http.app[GATE]
    for resolution in resolutions or ():
        if ("content" in resolution) == ("take" in resolution):
            raise ToolError(
                f"The resolution of {resolution['path']} needs either content or take"
            )
    async with gate.write(
        ctx,
        "merge_branch",
        "git:commit",
        repo,
        detail=lambda constraints: (
            f"merge {from_branch or 'the default branch'}"
            f" into branch {_prefixed(branch, constraints)}"
        ),
    ) as write:
        constraints = write.constraints
        branch = _prefixed(branch, constraints)
        if from_branch is None:
            async with gate.gh.get(f"/repos/{repo}") as resp:
                source: str = (await resp.json())["default_branch"]
        else:
            source = from_branch
        message = apply_prefix(
            f"Merge {source} into {branch}", constraints.get("message_prefix", "")
        )
        merged = None
        if not resolutions:
            merged = await _github_merge(gate.gh, repo, branch, source, message)
        if merged is None:
            # Conflicts the caller has resolved, or GitHub made no commit:
            # merging here finds there is nothing to merge, or which files
            # conflict.
            merged = await _build_merge(
                gate.gh, repo, branch, source, message, resolutions or ()
            )
        sha, write.url = merged
    return {"sha": sha, "branch": branch, "url": write.url}


async def _lock_inputs(gh: ClientSession, repo: str, root: str) -> dict[str, _Entry]:
    """The entry of each file in the tree ``root`` that gh-actions-lock reads.

    Found in one listing of the whole tree, as the actions a repository
    defines may be anywhere in it.
    """
    async with gh.get(
        f"/repos/{repo}/git/trees/{root}", params={"recursive": "1"}
    ) as resp:
        listing = await resp.json()
    if listing["truncated"]:
        raise ToolError(f"Cannot lock: {repo} has more files than GitHub lists at once")
    found: dict[str, _Entry] = {}
    for entry in listing["tree"]:
        path, mode = entry["path"], entry["mode"]
        if mode == _DIRECTORY or not reads(path):
            continue
        # Copied as it is, neither would be read as the file it stands for.
        if mode not in _REGULAR:
            raise ToolError(f"Cannot lock: {path} is a symlink or a submodule")
        if entry["size"] > _LOCK_FILE_BYTES:
            raise ToolError(f"Cannot lock: {path} is over {_LOCK_FILE_BYTES} bytes")
        found[path] = (mode, entry["sha"])
    if len(found) > _LOCK_FILES:
        raise ToolError(
            f"Cannot lock: {repo} has over {_LOCK_FILES} workflow and action files"
        )
    return found


def _written(path: str, content: bytes | None) -> FileEdit:
    """The edit that leaves the file at ``path`` with ``content``: gone, if ``None``."""
    if content is None:
        return {"path": path}
    try:
        return {"path": path, "content": content.decode()}
    except UnicodeDecodeError:
        raise ToolError(f"{path} is not valid UTF-8 text") from None


async def lock_actions(
    ctx: MCPRequest,
    repo: Repo,
    branch: Branch,
    workflows: Annotated[
        list[str] | None,
        Doc("Paths of the workflows to lock, e.g. '.github/workflows/ci.yml' (default: all)"),
    ] = None,
    relock: Annotated[
        bool,
        Doc(
            "Bring locked refs that have moved, like 'v4' or 'main', up to the"
            " commit they are at now (--relock)"
        ),
    ] = False,
    narrow: Annotated[
        bool,
        Doc(
            "Rewrite a partial version being locked, like 'v4', to the full one"
            " it is at (false: --no-narrow)"
        ),
    ] = True,
    local_actions: Annotated[
        Literal["migrate", "ignore"] | None,
        Doc(
            "For a local action ('./...') that uses other actions: 'migrate' has the"
            " workflows use it as '$/...', which is locked (--migrate-local-actions);"
            " 'ignore' leaves it as it is, unlocked (--ignore-local-actions)"
        ),
    ] = None,
) -> Locked:
    """Update the Actions lockfile (.github/workflows/actions.lock) of a branch.

    Runs GitHub's gh-actions-lock on the branch's workflows and commits what
    it changes: the lockfile, which pins every action they use to a commit,
    and any ``uses:`` it rewrites. Call it once a change to what a workflow
    uses is committed. Locking all workflows also drops the lockfile's
    entries for deleted ones. If it finds a problem it cannot fix, nothing
    is committed and the error lists what to change.
    """
    gate = ctx.http.app[GATE]
    # A workflow may use any action there is, and the lockfile tells of each
    # one's repository: its commits, tags and the actions it uses in turn.
    gate.check_everywhere(ctx, "lock_actions", "code:read", repo)
    async with gate.write(
        ctx,
        "lock_actions",
        "git:commit",
        repo,
        detail=lambda constraints: (
            f"lock the actions used on branch {_prefixed(branch, constraints)}"
        ),
    ) as write:
        branch = _prefixed(branch, write.constraints)
        message = apply_prefix(
            "Update the Actions lockfile", write.constraints.get("message_prefix", "")
        )

        head = await _branch_head(gate.gh, repo, branch)
        async with gate.gh.get(f"/repos/{repo}/git/commits/{head}") as resp:
            base_tree = (await resp.json())["tree"]["sha"]
        current = await _lock_inputs(gate.gh, repo, base_tree)
        files = {
            path: await _blob(gate.gh, repo, sha) for path, (_, sha) in current.items()
        }
        changed, findings = await ctx.http.app[ENGINE].lock(
            files,
            workflows=workflows or (),
            relock=relock,
            narrow=narrow,
            local_actions=local_actions,
        )
        if changed:
            edits = [_written(path, content) for path, content in sorted(changed.items())]
            modes = {path: mode for path, (mode, _) in current.items()}
            sha, write.url = await _commit_edits(
                gate, repo, branch, message, head, base_tree, edits, modes
            )
        else:
            # Nothing to commit: the lockfile already holds for the workflows.
            sha, write.url = head, f"https://github.com/{repo}/tree/{branch}"
    return {
        "sha": sha,
        "branch": branch,
        "url": write.url,
        "changed": sorted(changed),
        "findings": findings,
    }
