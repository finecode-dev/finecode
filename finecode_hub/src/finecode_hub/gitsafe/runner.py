"""Running git only inside Hub-owned repositories.

Every git and ssh process starts below the repositories root, with a
built environment that carries no user git or ssh defaults, no terminal
and no agent unless recorded. URLs arrive parsed; the credential is
selected and checked before any process starts. Outputs and stalls are
bounded, and on cancellation the whole process group dies with the
temporaries.
"""

from __future__ import annotations

import asyncio
import enum
import os
import shlex
import shutil
import signal
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .credentials import (
    CredentialHelper,
    CredentialRefused,
    GitCredential,
    SshAgentSocket,
    SshConfigFile,
    SshKeyFile,
    check_credential,
    select_credential,
)
from .objects import ObjectId
from .urls import RemoteUrl, UrlForm

_STALL_CHUNK = 65536
_STDERR_TAIL = 65536


class GitFailureCause(enum.StrEnum):
    CREDENTIAL_NOT_RECORDED = "credential-not-recorded"
    CREDENTIAL_UNUSABLE = "credential-unusable"
    PROMPT = "prompt"
    UNKNOWN_HOST_KEY = "unknown-host-key"
    ACCESS_REFUSED = "access-refused"
    NOT_FOUND = "not-found"
    STALLED = "stalled"
    TIMED_OUT = "timed-out"
    FAILED = "failed"


class GitRunError(Exception):
    """A Hub git operation that failed with a named cause."""

    def __init__(
        self, cause: GitFailureCause, url: RemoteUrl | None, detail: str = ""
    ) -> None:
        super().__init__(f"{cause.value}: {detail}")
        self.cause = cause
        self.url = url
        self.detail = detail


@dataclass(frozen=True)
class NetworkBounds:
    stall_s: float = 120.0
    total_s: float | None = None


@dataclass(frozen=True)
class RemoteRefs:
    head_symref: bytes | None
    refs: Mapping[bytes, ObjectId]


@dataclass(frozen=True)
class PackFiles:
    pack: Path
    index: Path


class _PromptCapture:
    """An askpass script that records prompts and always fails."""

    def __init__(self, directory: Path) -> None:
        self.script = directory / "askpass.sh"
        self.log = directory / "prompts.log"
        self.script.write_text(
            f'#!/bin/sh\nprintf \'%s\\n\' "$@" >> "{self.log}"\nexit 1\n',
            encoding="utf-8",
        )
        os.chmod(self.script, 0o755)

    def read(self) -> str:
        try:
            return self.log.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""


def _select_and_check(
    url: RemoteUrl,
    credentials: Sequence[GitCredential],
    forbidden_roots: Sequence[Path],
) -> GitCredential | None:
    """Select the credential for a URL and check it before any process."""
    try:
        selected = select_credential(url, credentials)
    except CredentialRefused as exc:
        raise GitRunError(
            GitFailureCause.CREDENTIAL_UNUSABLE,
            url,
            exc.detail or "unusable credential",
        ) from exc
    if selected is None:
        return None
    try:
        check_credential(selected, forbidden_roots=forbidden_roots)
    except CredentialRefused as exc:
        detail = str(exc.path) if exc.path is not None else ""
        if exc.detail:
            detail = f"{detail}: {exc.detail}" if detail else exc.detail
        raise GitRunError(GitFailureCause.CREDENTIAL_UNUSABLE, url, detail) from exc
    return selected


class HubGit:
    """Git operations confined to Hub-owned repositories."""

    def __init__(
        self,
        repositories_root: Path,
        *,
        environment: Mapping[str, str],
        user_home: Path,
    ) -> None:
        self._root = os.path.realpath(repositories_root)
        self._environment = dict(environment)
        self._home = Path(user_home)
        try:
            os.makedirs(self._root, exist_ok=True)
        except OSError:
            pass

    def _resolve(self, repository: PurePosixPath) -> Path:
        """Resolve a repository path below the root, or refuse it."""
        if repository.is_absolute():
            raise ValueError(f"repository escapes the root: {repository}")
        target = os.path.realpath(os.path.join(self._root, str(repository)))
        if target != self._root and not target.startswith(self._root + os.sep):
            raise ValueError(f"repository escapes the root: {repository}")
        return Path(target)

    def _base_env(self, prompt: _PromptCapture, ssh: str) -> dict[str, str]:
        env = dict(self._environment)
        env.pop("SSH_AUTH_SOCK", None)
        env.pop("SSH_AGENT_PID", None)
        env["HOME"] = str(self._home)
        env["XDG_CONFIG_HOME"] = str(self._home / ".config")
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env["GIT_CONFIG_SYSTEM"] = "/dev/null"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_ALLOW_PROTOCOL"] = "https:ssh"
        env["GIT_SSH_COMMAND"] = ssh
        env["GIT_ASKPASS"] = str(prompt.script)
        env["SSH_ASKPASS"] = str(prompt.script)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        return env

    def _ssh_command(self, credential: GitCredential | None, port: int | None) -> str:
        parts = ["ssh", "-F"]
        config: Path | None = None
        key: Path | None = None
        agent: str | None = None
        if isinstance(credential, SshConfigFile):
            config = credential.path
        elif isinstance(credential, SshKeyFile):
            key = credential.path
        elif isinstance(credential, SshAgentSocket):
            agent = os.fspath(credential.path)
        parts.append(str(config) if config is not None else "/dev/null")
        parts.extend(["-o", "IdentitiesOnly=yes"])
        parts.extend(["-o", "StrictHostKeyChecking=yes"])
        parts.extend(["-o", "NumberOfPasswordPrompts=1"])
        if config is None:
            parts.extend(["-o", "UserKnownHostsFile=/dev/null"])
        parts.extend(["-o", "GlobalKnownHostsFile=/dev/null"])
        if port is not None:
            parts.extend(["-p", str(port)])
        if key is not None:
            parts.extend(["-i", str(key)])
        if agent is not None:
            parts.extend(["-o", f"IdentityAgent={agent}"])
        return " ".join(shlex.quote(part) for part in parts)

    async def _spawn(
        self,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        stdin: int = asyncio.subprocess.DEVNULL,
    ) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd),
                env=env,
                stdin=stdin,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise GitRunError(
                GitFailureCause.FAILED, None, f"cannot start: {exc}"
            ) from exc

    async def _kill(self, proc: asyncio.subprocess.Process) -> None:
        try:
            if proc.returncode is None:
                os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=10.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass

    async def _drain(
        self, proc: asyncio.subprocess.Process, stall_s: float
    ) -> tuple[bytes, bytes, int]:
        """Read a process to completion, failing closed on a stall."""
        assert proc.stdout is not None
        assert proc.stderr is not None
        out_parts: list[bytes] = []
        err_parts: list[bytes] = []
        err_size = 0
        out_open = True
        err_open = True
        outstanding: set[asyncio.Task[bytes]] = set()
        try:
            while out_open or err_open:
                tasks: dict[asyncio.Task[bytes], str] = {}
                if out_open:
                    tasks[asyncio.ensure_future(proc.stdout.read(_STALL_CHUNK))] = "out"
                if err_open:
                    tasks[asyncio.ensure_future(proc.stderr.read(_STALL_CHUNK))] = "err"
                outstanding.update(tasks)
                try:
                    finished, _pending = await asyncio.wait(
                        set(tasks),
                        timeout=stall_s,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError:
                    for task in tasks:
                        task.cancel()
                    raise
                if not finished:
                    for task in tasks:
                        task.cancel()
                    await self._kill(proc)
                    raise GitRunError(
                        GitFailureCause.STALLED, None, "no output for stall interval"
                    )
                for task in tasks:
                    if task not in finished:
                        task.cancel()
                        outstanding.discard(task)
                for task in finished:
                    outstanding.discard(task)
                    chunk = task.result()
                    kind = tasks[task]
                    if not chunk:
                        if kind == "out":
                            out_open = False
                        else:
                            err_open = False
                        continue
                    if kind == "out":
                        out_parts.append(chunk)
                    else:
                        err_parts.append(chunk)
                        err_size += len(chunk)
                        while err_size > _STDERR_TAIL and len(err_parts) > 1:
                            err_size -= len(err_parts.pop(0))
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                await self._kill(proc)
                rc = await proc.wait()
            return b"".join(out_parts), b"".join(err_parts), rc
        finally:
            for task in list(outstanding):
                if not task.done():
                    task.cancel()

    async def _run_bounded(
        self, proc: asyncio.subprocess.Process, bounds: NetworkBounds
    ) -> tuple[bytes, bytes, int]:
        if bounds.total_s is None:
            try:
                return await self._drain(proc, bounds.stall_s)
            except asyncio.CancelledError:
                await self._kill(proc)
                raise
        try:
            return await asyncio.wait_for(
                self._drain(proc, bounds.stall_s), timeout=bounds.total_s
            )
        except asyncio.TimeoutError:
            await self._kill(proc)
            raise GitRunError(
                GitFailureCause.TIMED_OUT, None, "operation exceeded its time bound"
            ) from None
        except asyncio.CancelledError:
            await self._kill(proc)
            raise

    def _classify(
        self, stderr: bytes, prompt: str, had_credential: bool
    ) -> GitFailureCause:
        if prompt:
            return (
                GitFailureCause.PROMPT
                if had_credential
                else GitFailureCause.CREDENTIAL_NOT_RECORDED
            )
        text = stderr.decode("utf-8", errors="replace").lower()
        if "host key verification failed" in text or "strict host key checking" in text:
            return GitFailureCause.UNKNOWN_HOST_KEY
        if "identity file" in text and (
            "no such file" in text or "not accessible" in text
        ):
            return GitFailureCause.CREDENTIAL_UNUSABLE
        if any(
            marker in text
            for marker in (
                "not found",
                "does not appear to be",
                "does not exist",
                "no such repository",
                "could not find",
                " 404",
            )
        ):
            return GitFailureCause.NOT_FOUND
        if any(
            marker in text
            for marker in (
                "permission denied",
                "authentication failed",
                "auth failed",
                "access denied",
                "forbidden",
                " 401",
                " 403",
            )
        ):
            return GitFailureCause.ACCESS_REFUSED
        return GitFailureCause.FAILED

    async def _prepare(
        self,
        url: RemoteUrl,
        credentials: Sequence[GitCredential],
        forbidden_roots: Sequence[Path],
    ) -> tuple[dict[str, str], _PromptCapture, Path, GitCredential | None]:
        """Select and check the credential, then build the child environment."""
        credential = _select_and_check(url, credentials, forbidden_roots)
        if credential is None and url.form in (UrlForm.SSH, UrlForm.SCP):
            raise GitRunError(
                GitFailureCause.CREDENTIAL_NOT_RECORDED,
                url,
                f"no credential recorded for {url.text}",
            )
        staging = Path(tempfile.mkdtemp(prefix="hub-git-", dir=str(self._root)))
        prompt = _PromptCapture(staging)
        if url.form == UrlForm.HTTPS:
            helper: str | None = (
                credential.helper if isinstance(credential, CredentialHelper) else None
            )
            ssh = "ssh -F /dev/null -o BatchMode=yes"
            env = self._base_env(prompt, ssh)
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "credential.helper"
            env["GIT_CONFIG_VALUE_0"] = helper if helper is not None else ""
        else:
            ssh = self._ssh_command(credential, url.port)
            env = self._base_env(prompt, ssh)
        return env, prompt, staging, credential

    async def ls_remote(
        self,
        url: RemoteUrl,
        *,
        credentials: Sequence[GitCredential],
        forbidden_roots: Sequence[Path],
        bounds: NetworkBounds = NetworkBounds(),
    ) -> RemoteRefs:
        """List the refs at a URL without touching any clone."""
        env, prompt, staging, credential = await self._prepare(
            url, credentials, forbidden_roots
        )
        try:
            proc = await self._spawn(
                ["git", "ls-remote", "--symref", url.text], Path(self._root), env
            )
            try:
                out, err, rc = await self._run_bounded(proc, bounds)
            except GitRunError as exc:
                if exc.url is None:
                    exc.url = url
                raise
            if rc == 0:
                return _parse_ls_remote(out)
            prompt_text = prompt.read()
            cause = self._classify(err, prompt_text, credential is not None)
            detail = prompt_text or err.decode("utf-8", errors="replace").strip()
            raise GitRunError(cause, url, detail)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    async def fetch(
        self,
        repository: PurePosixPath,
        url: RemoteUrl,
        refspecs: Sequence[bytes],
        *,
        prune: bool,
        credentials: Sequence[GitCredential],
        forbidden_roots: Sequence[Path],
        bounds: NetworkBounds = NetworkBounds(),
    ) -> None:
        """Fetch refspecs from a URL into a Hub-owned repository."""
        repo_dir = self._resolve(repository)
        env, prompt, staging, credential = await self._prepare(
            url, credentials, forbidden_roots
        )
        argv = ["git", "fetch", "--progress", url.text]
        argv.extend(os.fsdecode(spec) for spec in refspecs)
        if prune:
            argv.append("--prune")
        try:
            proc = await self._spawn(argv, repo_dir, env)
            try:
                _out, err, rc = await self._run_bounded(proc, bounds)
            except GitRunError as exc:
                if exc.url is None:
                    exc.url = url
                raise
            if rc == 0:
                return
            prompt_text = prompt.read()
            cause = self._classify(err, prompt_text, credential is not None)
            detail = prompt_text or err.decode("utf-8", errors="replace").strip()
            raise GitRunError(cause, url, detail)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    async def init_bare(self, repository: PurePosixPath) -> Path:
        """Create a Hub-owned bare repository that never repacks or prunes."""
        repo_dir = self._resolve(repository)
        try:
            os.makedirs(repo_dir, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"cannot create repository: {exc}") from exc
        staging = Path(tempfile.mkdtemp(prefix="hub-git-", dir=str(self._root)))
        prompt = _PromptCapture(staging)
        env = self._base_env(prompt, "ssh -F /dev/null -o BatchMode=yes")
        try:
            proc = await self._spawn(
                ["git", "init", "--bare", str(repo_dir)], Path(self._root), env
            )
            try:
                _out, err, rc = await asyncio.wait_for(
                    self._drain(proc, 120.0), timeout=120.0
                )
            except asyncio.TimeoutError:
                await self._kill(proc)
                raise GitRunError(
                    GitFailureCause.FAILED, None, "init timed out"
                ) from None
            if rc != 0:
                raise GitRunError(
                    GitFailureCause.FAILED,
                    None,
                    err.decode("utf-8", errors="replace").strip(),
                )
            for key, value in (
                ("gc.auto", "0"),
                ("maintenance.auto", "false"),
                ("fetch.unpackLimit", "1"),
            ):
                proc = await self._spawn(
                    ["git", "-C", str(repo_dir), "config", key, value],
                    Path(self._root),
                    env,
                )
                try:
                    _out, err, rc = await asyncio.wait_for(
                        self._drain(proc, 120.0), timeout=120.0
                    )
                except asyncio.TimeoutError:
                    await self._kill(proc)
                    raise GitRunError(
                        GitFailureCause.FAILED, None, "init timed out"
                    ) from None
                if rc != 0:
                    raise GitRunError(
                        GitFailureCause.FAILED,
                        None,
                        err.decode("utf-8", errors="replace").strip(),
                    )
            return repo_dir
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    async def pack_objects(
        self,
        repository: PurePosixPath,
        *,
        include: Sequence[ObjectId],
        exclude: Sequence[ObjectId],
        into: Path,
    ) -> PackFiles | None:
        """Pack the included tips excluding the excluded ids, self-contained."""
        repo_dir = self._resolve(repository)
        present = await self._present(repo_dir, [*include, *exclude])
        want_include = [oid for oid in include if bytes(oid).hex() in present]
        want_exclude = [oid for oid in exclude if bytes(oid).hex() in present]
        if not want_include:
            return None
        revs = "".join(
            [oid.hex() + "\n" for oid in want_include]
            + [f"^{oid.hex()}\n" for oid in want_exclude]
        )
        staging = Path(tempfile.mkdtemp(prefix="hub-git-", dir=str(self._root)))
        prompt = _PromptCapture(staging)
        env = self._base_env(prompt, "ssh -F /dev/null -o BatchMode=yes")
        try:
            proc = await self._spawn(
                ["git", "pack-objects", "--revs", "--stdout"],
                repo_dir,
                env,
                stdin=asyncio.subprocess.PIPE,
            )
            assert proc.stdin is not None
            assert proc.stdout is not None
            assert proc.stderr is not None
            try:
                proc.stdin.write(revs.encode("ascii"))
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise GitRunError(
                    GitFailureCause.FAILED, None, f"cannot write: {exc}"
                ) from exc
            try:
                with open(into, "wb") as handle:
                    while True:
                        chunk = await proc.stdout.read(_STALL_CHUNK)
                        if not chunk:
                            break
                        handle.write(chunk)
            except OSError as exc:
                raise GitRunError(
                    GitFailureCause.FAILED, None, f"cannot write: {exc}"
                ) from exc
            err_parts: list[bytes] = []
            while True:
                chunk = await proc.stderr.read(_STALL_CHUNK)
                if not chunk:
                    break
                err_parts.append(chunk)
            rc = await proc.wait()
            if rc != 0:
                try:
                    os.unlink(into)
                except OSError:
                    pass
                raise GitRunError(
                    GitFailureCause.FAILED,
                    None,
                    b"".join(err_parts).decode("utf-8", errors="replace").strip(),
                )
            index = into.with_suffix(".idx")
            proc = await self._spawn(
                ["git", "index-pack", "-o", str(index), str(into)], repo_dir, env
            )
            _out, err, rc = await self._drain(proc, 120.0)
            if rc != 0:
                for path in (into, index):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                raise GitRunError(
                    GitFailureCause.FAILED,
                    None,
                    err.decode("utf-8", errors="replace").strip(),
                )
            return PackFiles(pack=into, index=index)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    async def _present(self, repo_dir: Path, oids: list[ObjectId]) -> set[str]:
        if not oids:
            return set()
        staging = Path(tempfile.mkdtemp(prefix="hub-git-", dir=str(self._root)))
        prompt = _PromptCapture(staging)
        env = self._base_env(prompt, "ssh -F /dev/null -o BatchMode=yes")
        try:
            proc = await self._spawn(
                ["git", "cat-file", "--batch-check"],
                repo_dir,
                env,
                stdin=asyncio.subprocess.PIPE,
            )
            assert proc.stdin is not None
            assert proc.stdout is not None
            request = "".join(oid.hex() + "\n" for oid in oids)
            try:
                proc.stdin.write(request.encode("ascii"))
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
            found: set[str] = set()
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text or text.endswith(" missing"):
                    continue
                found.add(text.split()[0])
            await proc.wait()
            return found
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def _parse_ls_remote(data: bytes) -> RemoteRefs:
    """Parse ls-remote --symref output into names and tip ids."""
    symref: bytes | None = None
    refs: dict[bytes, ObjectId] = {}
    for line in data.split(b"\n"):
        if not line:
            continue
        if line.startswith(b"ref: "):
            target, _, _ = line[len(b"ref: ") :].partition(b"\t")
            symref = target
            continue
        sha, tab, name = line.partition(b"\t")
        if not tab or len(sha) != 40:
            raise GitRunError(
                GitFailureCause.FAILED, None, "malformed ls-remote output"
            )
        try:
            oid = bytes.fromhex(sha.decode("ascii"))
        except ValueError as exc:
            raise GitRunError(
                GitFailureCause.FAILED, None, "malformed ls-remote output"
            ) from exc
        if name == b"HEAD" or name.endswith(b"^{}"):
            continue
        refs[name] = ObjectId(oid)
    return RemoteRefs(head_symref=symref, refs=refs)
