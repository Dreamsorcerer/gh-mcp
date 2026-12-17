"""A push as git makes one, for where GitHub's API cannot write.

GitHub's API creates git objects only for those who may push to a repository
as a whole. Someone the author of a pull request lets edit its branch ("Allow
edits from maintainers") may push to that one branch and to nothing else of
the repository, which takes git's own protocol: the new objects, built here,
sent as a pack over HTTP along with the branch's move to the commit among them.
"""

import hashlib
import io
import logging
import struct
import zlib
from collections.abc import Iterator, Mapping, Sequence
from typing import Final

from aiohttp import ClientSession, hdrs
from aiohttp_mcp_server import ToolError

BLOB: Final = "blob"
TREE: Final = "tree"
COMMIT: Final = "commit"
# The number a pack has for each kind of object.
_PACKED: Final = {COMMIT: 1, TREE: 2, BLOB: 3}
_DIRECTORY: Final = "040000"
_SERVICE: Final = "git-receive-pack"
# What the repository's git is asked to do in answering a push: report whether
# it took it, apart from whatever else it has to say.
_ASKED: Final = ("report-status", "side-band-64k")
# How much of what else it says is shown to the model.
_MAX_SAID: Final = 500

# New objects, by the sha git knows each by: its kind and content.
Objects = dict[str, tuple[str, bytes]]

logger = logging.getLogger("gh_mcp")


def object_sha(kind: str, content: bytes) -> str:
    """The sha git knows an object of this kind and content by."""
    header = f"{kind} {len(content)}\0".encode()
    return hashlib.sha1(header + content, usedforsecurity=False).hexdigest()


def store(objects: Objects, kind: str, content: bytes) -> str:
    """Add an object to ``objects``: its sha."""
    sha = object_sha(kind, content)
    objects[sha] = (kind, content)
    return sha


def tree_object(entries: Mapping[str, tuple[str, str]]) -> bytes:
    """The content of the tree holding ``entries``: by name, each one's (mode, sha)."""

    def order(name: str) -> bytes:
        # git sorts a directory as though its name ended in "/".
        return name.encode() + (b"/" if entries[name][0] == _DIRECTORY else b"")

    content = bytearray()
    for name in sorted(entries, key=order):
        mode, sha = entries[name]
        # Without the zero that GitHub puts before a directory's mode.
        content += b"%s %s\0" % (mode.lstrip("0").encode(), name.encode())
        content += bytes.fromhex(sha)
    return bytes(content)


def commit_object(
    tree: str, parents: Sequence[str], author: str, when: int, message: str
) -> bytes:
    """The content of a commit of ``tree``, made by ``author`` at the time ``when``.

    Who is named as git does, "name <email>", and is its committer too.
    """
    by = f"{author} {when} +0000"
    lines = [
        f"tree {tree}",
        *(f"parent {parent}" for parent in parents),
        f"author {by}",
        f"committer {by}",
        "",
        message,
    ]
    return "\n".join(lines).encode()


def _pack(objects: Objects) -> bytes:
    """``objects`` as a pack: each one whole, none as its difference from another."""
    pack = bytearray(b"PACK" + struct.pack(">II", 2, len(objects)))
    for kind, content in objects.values():
        # An object's kind and size: four bits of the size beside the kind,
        # then seven at a time, each byte flagged if another follows it.
        size = len(content)
        byte, size = _PACKED[kind] << 4 | size & 0x0F, size >> 4
        while size:
            pack.append(byte | 0x80)
            byte, size = size & 0x7F, size >> 7
        pack.append(byte)
        pack += zlib.compress(content)
    return bytes(pack) + hashlib.sha1(pack, usedforsecurity=False).digest()


def _line(content: bytes) -> bytes:
    """``content`` as a line of git's protocol: after its length, which counts itself."""
    return b"%04x" % (len(content) + 4) + content


def _lines(data: bytes) -> Iterator[bytes]:
    """The content of each line in ``data``, bar those that only end a section.

    Raises ValueError if that is not such lines, each of them whole.
    """
    at = 0
    while at < len(data):
        length = int(data[at : at + 4], 16)
        if length > 4:
            line = data[at + 4 : at + length]
            if len(line) != length - 4:
                raise ValueError("cut short")
            yield line
        at += max(length, 4)


def _advertised(data: bytes) -> tuple[dict[str, str], set[str]]:
    """What a repository tells a push: the sha each ref is at, and what its git can do."""
    refs: dict[str, str] = {}
    able: set[str] = set()
    for line in _lines(data):
        if line.startswith(b"#"):
            continue  # Names the service that is answering.
        ref, _, capabilities = line.partition(b"\0")
        able.update(capabilities.decode(errors="replace").split())
        sha, _, name = ref.decode(errors="replace").rstrip("\n").partition(" ")
        refs[name] = sha
    return refs, able


async def send(
    git: ClientSession, repo: str, branch: str, old: str, new: str, objects: Objects | bytes
) -> None:
    """Push ``objects`` to ``repo``, moving ``branch`` from the commit ``old`` to ``new``.

    Takes loose objects or a pack made by git. The branch is moved only
    while it is still at ``old``, which ``new`` is to descend from.
    """
    ref = f"refs/heads/{branch}"
    async with git.get(f"/{repo}.git/info/refs", params={"service": _SERVICE}) as resp:
        advertisement = await resp.read()
    try:
        refs, able = _advertised(advertisement)
    except ValueError:
        raise ToolError(f"{repo} did not answer as a git repository does") from None
    if not able.issuperset(_ASKED):
        raise ToolError(f"{repo} is served by a git that this server cannot push to")
    if refs.get(ref) != old:
        raise ToolError(f"{branch} has moved on from {old} since it was read: call again")

    command = f"{old} {new} {ref}\0 {' '.join(_ASKED)} agent=gh-mcp".encode()
    pack = objects if isinstance(objects, bytes) else _pack(objects)
    async with git.post(
        f"/{repo}.git/{_SERVICE}",
        # As a file, which is sent a piece at a time however large the pack.
        data=io.BytesIO(_line(command) + b"0000" + pack),
        headers={
            hdrs.CONTENT_TYPE: f"application/x-{_SERVICE}-request",
            hdrs.ACCEPT: f"application/x-{_SERVICE}-result",
        },
    ) as resp:
        answer = await resp.read()

    # The answer comes in bands: the report in the first, and in the others
    # whatever git, or GitHub through it, has to say of the push.
    report, said = bytearray(), bytearray()
    try:
        for line in _lines(answer):
            if line[0] == 1:
                report += line[1:]
            else:
                said += line[1:] if line[0] in {2, 3} else line
        status = [
            line.decode(errors="replace").rstrip("\n")
            for line in _lines(bytes(report))
        ]
    except ValueError:
        status = []
    if status[:1] == ["unpack ok"] and f"ok {ref}" in status:
        return
    refused = [
        line.removeprefix(f"ng {ref} ") for line in status if line != "unpack ok"
    ]
    # Less the byte that GitHub has mark where the pack ended.
    words = " ".join(said.replace(b"\0", b"").decode(errors="replace").split())
    words = words[:_MAX_SAID]
    if refused:
        why = "; ".join(filter(None, (*refused, words)))
        problem = f"GitHub refused the push to {branch} of {repo}: {why}"
    else:
        problem = (
            f"GitHub did not report whether it took the push to {branch} of {repo}."
            " It may have been made all the same, so check before retrying."
            f" It said: {words or 'nothing'}"
        )
    logger.warning("Pushing %s: %s", new, problem)
    raise ToolError(problem)
