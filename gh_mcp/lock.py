"""gh-actions-lock, GitHub's tool for the Actions lockfile, run on a repository's files.

It works on a checkout, pinning the actions that the workflows there use in
``.github/workflows/actions.lock``. Here it is given a copy of just the files
it reads of one, and what it makes of them is read back.

It is one program, with need of nothing else installed: not of the gh CLI,
which it is released as an extension of, nor of git. So this server fetches
the release of it that it runs, rather than have one installed for it.
"""

import asyncio
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, TypedDict

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from aiohttp_mcp_server import ToolError

LOCKFILE: Final = ".github/workflows/actions.lock"
_PROGRAM: Final = "gh-actions-lock"
# The release of it that is run, and where GitHub publishes that. What is there
# for each machine this server may be on, as uname names them, is given with
# its SHA-256, by which it is known: nothing else is ever run in its place.
_VERSION: Final = "v0.5.1"
_RELEASES: Final = "https://github.com/github/gh-actions-lock/releases/download"
_BUILDS: Final = {
    "x86_64": (
        "linux-amd64",
        "94009f287cfcc046ff371824824c203a8a44c981ca2dac344052744897c29c3a",
    ),
    "aarch64": (
        "linux-arm64",
        "b51f0ba96784950bf945272c7e0d3f9fb4c53d378b37070f8eb6cdbe71b190a8",
    ),
}
# It is some 9 MB.
_FETCH_TIMEOUT: Final = ClientTimeout(total=30)
# A run takes seconds, and an MCP client waits only minutes for a tool.
_TIMEOUT: Final = 120
# How much of what a failed run printed is shown to the model.
_MAX_ERROR: Final = 1000
# What a run puts right as it writes. One that something else stops from
# writing reports these too, though they are not what stopped it.
_FIXED: Final = frozenset({"not-pinned", "ref-changed", "stale"})
# What a run is not to have of this server's environment, to be as set up
# here whatever that holds: the tool's own settings, which can point it at
# other files or have it trust any certificate; another token; and the marks
# of a CI job, in which it retries for longer than a call may take.
_OWN_SETTINGS: Final = "GH_ACTIONS_LOCK_"
_NOT_INHERITED: Final = frozenset({"CI", "GITHUB_ACTIONS", "GITHUB_TOKEN"})

logger = logging.getLogger("gh_mcp")


class Finding(TypedDict):
    """Something gh-actions-lock reports of a workflow, or of an action it uses."""

    severity: str
    category: str
    workflow: str | None
    dependency: str | None
    detail: str
    remediation: str | None


def _is_workflow(path: str) -> bool:
    directory, _, name = path.rpartition("/")
    return directory == ".github/workflows" and name.endswith((".yml", ".yaml"))


def reads(path: str) -> bool:
    """Whether gh-actions-lock reads the file a repository has at ``path``.

    Those are its workflows and their lockfile, its Dependabot configuration
    (which sets how new a release is worth a warning) and every action it
    defines: a workflow may use any of them, as may they each other.
    """
    return (
        _is_workflow(path)
        or path in {LOCKFILE, ".github/dependabot.yml", ".github/dependabot.yaml"}
        or path.rpartition("/")[2] in {"action.yml", "action.yaml"}
    )


def _local(root: Path, path: str) -> Path:
    """Where the file a repository has at ``path`` goes in a copy of it at ``root``."""
    parts = path.split("/")
    if not {"", ".", ".."}.isdisjoint(parts):
        raise ToolError(f"Cannot lock: {path!r} is no path for a file to be copied to")
    return root.joinpath(*parts)


def _content(file: Path) -> bytes | None:
    return file.read_bytes() if file.is_file() else None


def _kept() -> Path:
    """Where the release is kept once fetched: in the cache of this server's user."""
    cache = os.environ.get("XDG_CACHE_HOME", "")
    # Which is to be an absolute path, and is otherwise as good as not set.
    if not os.path.isabs(cache):
        cache = os.path.expanduser("~/.cache")
    return Path(cache, "gh-mcp", _PROGRAM)


def _is_release(file: Path, sha256: str) -> bool:
    """Whether ``file`` is what GitHub published with that SHA-256, whole and unaltered."""
    try:
        with file.open("rb") as content:
            return hashlib.file_digest(content, "sha256").hexdigest() == sha256
    except OSError:
        return False


async def _release() -> Path:
    """gh-actions-lock as released for this machine, fetched if it is not kept here yet.

    What is kept is checked each time, and fetched anew if it is anything
    else: only what GitHub published is ever run, and given this server's token.
    """
    machine = os.uname().machine
    if machine not in _BUILDS:
        raise ToolError(
            f"{_PROGRAM} is not released for the machine this server is on ({machine})"
        )
    build, sha256 = _BUILDS[machine]
    program = _kept()
    if _is_release(program, sha256):
        return program
    url = f"{_RELEASES}/{_VERSION}/{build}"
    try:
        async with (
            ClientSession(timeout=_FETCH_TIMEOUT, raise_for_status=True) as session,
            session.get(url) as response,
        ):
            content = await response.read()
        if hashlib.sha256(content).hexdigest() != sha256:
            raise ValueError(f"{len(content)} bytes that are not the release")
        program.parent.mkdir(parents=True, exist_ok=True)
        # Moved into place whole: nothing less is ever there to be run.
        with tempfile.TemporaryDirectory(dir=program.parent) as fetched:
            whole = Path(fetched, _PROGRAM)
            whole.write_bytes(content)
            whole.chmod(0o755)
            whole.replace(program)
    except (ClientError, TimeoutError, OSError, ValueError) as error:
        logger.warning(
            "%s %s could not be fetched from %s to %s: %s: %s",
            _PROGRAM,
            _VERSION,
            url,
            program,
            type(error).__name__,
            error,
        )
        raise ToolError(
            f"{_PROGRAM} could not be fetched for this server (its log says why)"
        ) from None
    return program


def _findings(report: str) -> list[Finding] | None:
    """What a run reports having found, or ``None`` if it printed no such report."""
    try:
        return [
            {
                "severity": found["severity"],
                "category": found["category"],
                # Empty for what is found of the repository as a whole.
                "workflow": found.get("workflow") or None,
                "dependency": found.get("dependency"),
                "detail": found["detail"],
                "remediation": found.get("remediation"),
            }
            for found in json.loads(report)["findings"]
        ]
    except (ValueError, LookupError, TypeError, AttributeError):
        return None


def _blocked(findings: Sequence[Finding]) -> ToolError:
    """The error of a run that wrote nothing, for the problems it cannot fix."""
    errors = [f for f in findings if f["severity"] == "error"]
    stopping = [f for f in errors if f["category"] not in _FIXED] or errors or findings
    lines = []
    for finding in stopping:
        subject = "".join(
            f"{part}: " for part in (finding["workflow"], finding["dependency"]) if part
        )
        line = f"- {subject}{finding['detail']} ({finding['category']})"
        if finding["remediation"]:
            line += f": {finding['remediation']}"
        lines.append(line)
    return ToolError(
        "gh-actions-lock changed nothing, as it cannot fix:\n" + "\n".join(lines)
    )


@dataclass(frozen=True, slots=True)
class LockEngine:
    """gh-actions-lock as this server runs it: for a GitHub host, with its token."""

    # The web host, as the tool names GitHub: "github.com", or a GHE.com tenant's.
    hostname: str
    token: str

    async def lock(
        self,
        files: Mapping[str, bytes],
        *,
        workflows: Sequence[str] = (),
        relock: bool = False,
        narrow: bool = True,
        local_actions: Literal["migrate", "ignore"] | None = None,
    ) -> tuple[dict[str, bytes | None], list[Finding]]:
        """Lock the actions used by the workflows among ``files``, a repository's by path.

        All of its workflows, unless ``workflows`` gives the paths of some.
        Returns the files this changes, by path (``None`` for one it removes),
        and what the run has to report besides. A run finding a problem it
        cannot fix changes nothing: that raises, for the model to act on.
        """
        for path in workflows:
            # Which also keeps one from being taken for an option.
            if path not in files or not _is_workflow(path):
                raise ToolError(
                    f"No workflow {path}: those are the .yml and .yaml files"
                    " of .github/workflows"
                )
        args = ["--no-interactive", "--hostname", self.hostname, "--json=findings"]
        if relock:
            args.append("--relock")
        if not narrow:
            args.append("--no-narrow")
        if local_actions is not None:
            args.append(f"--{local_actions}-local-actions")

        program = await _release()
        with tempfile.TemporaryDirectory(prefix="gh-mcp-lock-") as checkout:
            root = Path(checkout)
            for path, content in files.items():
                target = _local(root, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            code, report, errors = await self._run(program, root, [*args, "--", *workflows])
            # 0: locked. 1: nothing written, for the problems it reports.
            findings = _findings(report) if code in {0, 1} else None
            if findings is None:
                logger.warning("gh-actions-lock failed (exit %s): %s", code, errors)
                raise ToolError(
                    f"gh-actions-lock failed (exit {code}): {errors.strip()[-_MAX_ERROR:]}"
                )
            if code == 1:
                raise _blocked(findings)
            after = {path: _content(_local(root, path)) for path in {*files, LOCKFILE}}
        changed = {
            path: content for path, content in after.items() if content != files.get(path)
        }
        return changed, findings

    async def _run(
        self, program: Path, root: Path, args: Sequence[str]
    ) -> tuple[int, str, str]:
        """Run ``program`` in the checkout at ``root``: its exit code, output and errors."""
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(_OWN_SETTINGS) and name not in _NOT_INHERITED
        }
        env["GH_TOKEN"] = self.token
        # There is no .git for it to find the checkout's root by.
        env["GH_ACTIONS_LOCK_REPO_ROOT"] = str(root)
        try:
            proc = await asyncio.create_subprocess_exec(
                program,
                *args,
                cwd=root,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            # Where it is kept may be somewhere that nothing is let run from.
            logger.warning("%s could not be run: %s", program, error)
            raise ToolError(
                f"{_PROGRAM} cannot be run on this server: {error.strerror or error}"
            ) from None
        try:
            async with asyncio.timeout(_TIMEOUT):
                out, err = await proc.communicate()
        except TimeoutError:
            raise ToolError(
                f"{_PROGRAM} did not finish within {_TIMEOUT} seconds"
            ) from None
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        assert proc.returncode is not None
        return proc.returncode, self._shown(out), self._shown(err)

    def _shown(self, printed: bytes) -> str:
        """What the tool printed, as may be shown to the model: never the token."""
        text = printed.decode(errors="replace")
        return text.replace(self.token, "***") if self.token else text


ENGINE: Final = web.AppKey("ENGINE", LockEngine)
