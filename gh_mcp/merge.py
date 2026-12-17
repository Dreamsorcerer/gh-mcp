"""Three-way merges for Git writes, including cherry-picks in a bare repository."""

import asyncio
import os
import re
import signal
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Final, Literal, NotRequired, TypedDict

from aiohttp import ClientSession
from aiohttp_mcp_server import ToolError
from yarl import URL

from .github import git_identity
from .policy import apply_prefix

_TIMEOUT: Final = 120
_REQUIREMENT: Final = "cherry_pick requires Git 2.40 or newer on the server"
# A file's (mode, sha) in a tree or a stage of the index.
_Entry = tuple[str, str]


class PickResolution(TypedDict):
    """Settle one conflict with merged text or by taking one side's version.

    ``branch`` is the destination, ``commit`` the commit being picked. Taking
    a side without the file deletes it.
    """

    path: str
    content: NotRequired[str]
    take: NotRequired[Literal["branch", "commit"]]


def merged_mode(
    base: _Entry | None, ours: _Entry | None, theirs: _Entry | None
) -> str | None:
    """The mode of a file merged from these versions: the side changing it wins."""
    was, mine, their = (entry and entry[0] for entry in (base, ours, theirs))
    return (mine if their == was else their) or mine or their


@dataclass(slots=True)
class _Git:
    root: str
    env: dict[str, str]

    async def run(self, command: str, *args: str, data: bytes = b"") -> bytes:
        """Run git without a shell, including for the blobs it fetches on demand."""
        proc = await asyncio.create_subprocess_exec(
            "git",
            command,
            *args,
            cwd=self.root,
            env=self.env,
            start_new_session=True,
            stdin=asyncio.subprocess.PIPE if data else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await proc.communicate(data or None)
        finally:
            if proc.returncode is None:
                # A fetch can have an HTTP helper still using the repository.
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        if proc.returncode:
            secret = self.env["GIT_CONFIG_VALUE_0"].split()[-1]
            why = err.decode(errors="replace").replace(secret, "***").strip()
            raise ToolError(f"Cannot cherry-pick: git {command} failed: {why[:500]}")
        return out

    async def oid(self, command: str, *args: str, data: bytes = b"") -> str:
        return (await self.run(command, *args, data=data)).decode().strip()

    async def merge(
        self,
        parent: str | None,
        head: str,
        source: str,
        resolutions: Sequence[PickResolution],
    ) -> str:
        """Merge relative to the picked parent, not the branches' common ancestor."""
        # A root commit adds its files to an empty tree. Git 2.40 needs a
        # commit for the base, so give it a local one, never pushed.
        base = parent or await self.oid("commit-tree", await self.oid("mktree"))
        # --stdin gives the status separately from git's exit code: 0 means
        # conflicts, possibly even without conflicted files (directory renames).
        out = await self.run(
            "merge-tree",
            "--write-tree",
            "--stdin",
            "--no-messages",
            "-z",
            data=f"{base} -- {head} {source}\n".encode(),
        )
        clean, tree, *stages = out.decode().rstrip("\0").split("\0")
        if clean == "0" and not stages:
            raise ToolError("Cherry-pick conflict that cannot be settled file by file")
        conflicts: dict[str, dict[str, _Entry]] = {}
        for stage in stages:
            meta, path = stage.split("\t", 1)
            stage_mode, sha, number = meta.split()
            conflicts.setdefault(path, {})[number] = (stage_mode, sha)

        settled = {r["path"]: r for r in resolutions}
        if len(settled) != len(resolutions):
            raise ToolError("Give each conflicting path only once in resolutions")
        if stray := [p for p in settled if p not in conflicts]:
            raise ToolError(f"Not in conflict: {', '.join(stray)}")
        if missing := [p for p in conflicts if p not in settled]:
            raise ToolError(
                f"Cherry-pick conflict: {', '.join(missing)}. Call again with resolutions"
                " for each file: give content, or take 'branch' or 'commit'. Read the"
                f" versions with get_file at {head} (branch), {source} (commit)"
                + (f" or {parent} (parent)." if parent else ".")
            )
        if not conflicts:
            return tree

        # Only replace the conflicted entries of git's result. Paths go to the
        # index as NUL-delimited data, never to the filesystem or a pathspec.
        updates = bytearray()
        for path, sides in conflicts.items():
            resolution = settled[path]
            if ("content" in resolution) == ("take" in resolution):
                raise ToolError(f"The resolution of {path} needs either content or take")
            if "content" in resolution:
                mode = merged_mode(sides.get("1"), sides.get("2"), sides.get("3"))
                blob = await self.oid(
                    "hash-object", "-w", "--stdin", data=resolution["content"].encode()
                )
                entry = ("100755" if mode == "100755" else "100644", blob)
            else:
                side = "2" if resolution["take"] == "branch" else "3"
                entry = sides.get(side, ("0", "0" * 40))
            updates += f"{entry[0]} {entry[1]}\t{path}\0".encode()
        await self.run("read-tree", tree)
        await self.run("update-index", "-z", "--index-info", data=bytes(updates))
        return await self.oid("write-tree", "--missing-ok")


@asynccontextmanager
async def _repository(url: URL, authorization: str) -> AsyncIterator[_Git]:
    """A private bare repository with only the server's GitHub as its remote."""
    try:
        async with asyncio.timeout(_TIMEOUT):
            with tempfile.TemporaryDirectory() as root:
                git = _Git(
                    root,
                    {
                        "PATH": os.environ.get("PATH", os.defpath),
                        "HOME": root,
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_CONFIG_GLOBAL": os.devnull,
                        "GIT_ATTR_NOSYSTEM": "1",
                        "GIT_TERMINAL_PROMPT": "0",
                        "GIT_ALLOW_PROTOCOL": url.scheme,
                        "GIT_CONFIG_COUNT": "2",
                        "GIT_CONFIG_KEY_0": "http.extraHeader",
                        "GIT_CONFIG_VALUE_0": f"Authorization: {authorization}",
                        "GIT_CONFIG_KEY_1": "http.followRedirects",
                        "GIT_CONFIG_VALUE_1": "false",
                    },
                )
                # Earlier merge-tree versions cannot take an explicit base.
                # Check before fetching anything from the repository.
                try:
                    version = (await git.run("version")).decode().strip()
                except FileNotFoundError:
                    raise ToolError(f"{_REQUIREMENT}; git was not found on PATH") from None
                match = re.match(r"git version (\d+)\.(\d+)", version)
                if not match or (int(match[1]), int(match[2])) < (2, 40):
                    raise ToolError(f"{_REQUIREMENT}; found {version}")
                await git.run("init", "--bare", "--template=", "-q")
                await git.run("remote", "add", "origin", str(url))
                yield git
    except TimeoutError:
        raise ToolError(f"Cherry-pick did not finish within {_TIMEOUT} seconds") from None
    except OSError as exc:
        raise ToolError(f"Cannot run git for a cherry-pick: {exc}") from None
    except UnicodeDecodeError:
        raise ToolError("Cannot cherry-pick: expected UTF-8 metadata and paths") from None


async def pick(
    gh: ClientSession,
    url: URL,
    authorization: str,
    head: str,
    source: str,
    *,
    mainline: int | None,
    resolutions: Sequence[PickResolution],
    message_prefix: str,
) -> tuple[str, bytes] | None:
    """Build one single-parent commit and its pack, or None for an empty pick.

    Fetch just the tips and their parents, with blobs on demand. No checkout,
    hooks, submodules, inherited git configuration or credentials in the URL.
    Only the caller can publish the result, with the usual ref check.
    """
    async with _repository(url, authorization) as git:
        await git.run(
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--depth=2",
            "--filter=blob:none",
            "origin",
            head,
            source,
        )
        metadata = await git.run(
            "log",
            "-1",
            "--format=format:%H%x00%P%x00%an%x00%ae%x00%aI%x00%B",
            source,
        )
        if not metadata.startswith(source.encode() + b"\0"):
            raise ToolError(f"{source} is not a commit")
        _, parent_ids, name, email, date, message = metadata.decode().split("\0", 5)
        parents = parent_ids.split()
        if len(parents) > 1 and mainline is None:
            raise ToolError(
                f"{source} is a merge: give mainline (1 to {len(parents)}) to pick the"
                f" changes relative to that parent. Parents: {', '.join(parents)}"
            )
        if mainline is not None and mainline > len(parents):
            raise ToolError(f"{source} has no parent {mainline}")
        parent = parents[(mainline or 1) - 1] if parents else None
        git.env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_AUTHOR_DATE=date)
        if parent is None:
            git.env.update(GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
        tree = await git.merge(parent, head, source, resolutions)
        if tree == await git.oid("rev-parse", f"{head}^{{tree}}"):
            return None

        committer, address = await git_identity(gh)
        git.env.update(GIT_COMMITTER_NAME=committer, GIT_COMMITTER_EMAIL=address)
        message = apply_prefix(message, message_prefix).rstrip("\n")
        message += f"\n\n(cherry picked from commit {source})\n"
        sha = await git.oid("commit-tree", tree, "-p", head, data=message.encode())
        # Both inputs are already at the receiving repository. In particular a
        # binary file taken unchanged from the source need never be downloaded.
        pack = await git.run(
            "pack-objects",
            "--revs",
            "--stdout",
            "--no-sparse",
            data=f"{sha}\n^{head}\n^{source}\n".encode(),
        )
        return sha, pack
