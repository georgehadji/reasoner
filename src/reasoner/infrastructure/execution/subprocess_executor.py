"""SubprocessExecutor — sandboxed subprocess execution for PoT verification.

Runs Python code in an isolated tempdir with:
  - Resource limits (CPU/wall timeout, memory cap)
  - A scrubbed environment (PATH and HOME only). No network or filesystem
    block: the AST guard is bypassable, so the wiring refuses this executor
    on a host holding secrets (see secret_env_names)
  - AST safety guard (import allowlist, blocked patterns)
  - Output byte cap

Platform notes:
  - POSIX: resource.RLIMIT_AS for memory, SIGALRM for timeout
  - Windows: psutil for memory monitoring, CREATE_NO_WINDOW for process,
    subprocess timeout= param (Python 3.12+)

Architecture:
  Implements CodeExecutorPort from core/ports/.  Phases depend on the
  port, never on this adapter.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import signal
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path

from reasoner.core.code_safety import CodeSafetyError, check_code_safety
from reasoner.core.exec_constants import (
    EXEC_DEFAULT_TIMEOUT_MS,
    EXEC_MAX_OUTPUT_BYTES,
    EXEC_MEM_LIMIT_MB,
)
from reasoner.core.ports.code_executor import (
    ExecutionLimits,
    ExecutionResult,
)
from reasoner.infrastructure.execution.sandbox_worker.docker_runner import _collect

logger = logging.getLogger(__name__)

_IS_WINDOWS = platform.system() == "Windows"

# Variable names that look like credentials: an underscore-separated part that
# ends in one of these words (OPENAI_API_KEY, GH_TOKEN, OPENAIAPIKEY), so
# TOKENIZERS_PARALLELISM or KEYCLOAK_URL do not count. Still broad: a false
# match only means subprocess mode refuses to run, a miss means a leak.
_SECRET_NAME = re.compile(
    r"(?:^|_)[A-Z0-9]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE|DSN|WEBHOOK)S?(?:_|$)"
    r"|DATABASE_URL"
)


def secret_env_names(environ: Mapping[str, str]) -> list[str]:
    """Names of the non-empty, secret-looking variables in ``environ``.

    The child below gets a scrubbed environment, but that is not enough: the
    AST guard can be bypassed (e.g. ``inspect.importlib``), and the child can
    then read the parent's ``/proc/<pid>/environ`` or ``.env`` and open a
    socket. So the wiring refuses this executor while any of these are set.

    This looks at the environment only. Secret files the user can read stay
    readable (``~/.ssh``, ``~/.aws/credentials``, a ``.env`` that was not
    loaded), so an empty result does not make the host safe to run it on.
    """
    return sorted(
        name for name, value in environ.items() if value and _SECRET_NAME.search(name.upper())
    )


def _kill(proc: asyncio.subprocess.Process) -> None:
    """Kill the child, and on POSIX everything in its process group."""
    try:
        if sys.platform == "win32":  # not _IS_WINDOWS: mypy narrows only on this
            if proc.returncode is None:
                proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # it exited on its own


class SubprocessExecutor:
    """Execute Python code in an isolated subprocess.

    Thread-safety: uses tempfile.mkdtemp() per execution — no shared state.
    """

    def __init__(self, python_path: str | None = None) -> None:
        self._python_path = python_path or sys.executable

    async def execute(
        self,
        code: str,
        *,
        language: str = "python",
        stdin: str = "",
        limits: ExecutionLimits | None = None,
    ) -> ExecutionResult:
        if limits is None:
            limits = ExecutionLimits(
                timeout_ms=EXEC_DEFAULT_TIMEOUT_MS,
                memory_limit_mb=EXEC_MEM_LIMIT_MB,
                max_output_bytes=EXEC_MAX_OUTPUT_BYTES,
            )

        # 1. AST safety guard
        try:
            check_code_safety(code)
        except CodeSafetyError as exc:
            return ExecutionResult(
                success=False,
                stderr=str(exc),
                exit_code=-1,
                blocked=True,
                blocked_reason=str(exc),
            )

        # 2. Write code to tempdir
        script_path = None
        tmpdir = None
        try:
            tmpdir = Path(tempfile.mkdtemp(prefix="reasoner_exec_"))
            script_path = tmpdir / "script.py"
            # No dedent: it strips the header's indent only when `code` is also
            # indented, so any multi-line code left the header lines indented.
            script_path.write_text(
                f"import sys\nsys.path.insert(0, '')\n{code}\n",
                encoding="utf-8",
            )

            # 3. Build the subprocess command
            cmd = [
                self._python_path,
                "-I",   # isolated mode (no user site-packages)
                "-S",   # don't import site (minimal startup)
                str(script_path),
            ]

            # 4. Environment: PATH and HOME only, so no inherited secrets. This does
            #    not block the network.
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": tmpdir.as_posix(),
            }

            # POSIX: resource.RLIMIT_AS memory cap
            preexec_fn = None
            if not _IS_WINDOWS:
                import resource
                mem_bytes = limits.memory_limit_mb * 1024 * 1024
                cpu_sec = max(1, -(-limits.timeout_ms // 1000)) + 1
                file_bytes = limits.max_output_bytes
                def _set_limits():
                    try:
                        resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
                        # CPU cap too: the child outlives a caller that stops waiting.
                        resource.setrlimit(resource.RLIMIT_CPU, (cpu_sec, cpu_sec))
                        # The allowlist gives the code no way to fork or to write a
                        # file, so these only stop code that got past the guard.
                        resource.setrlimit(resource.RLIMIT_FSIZE, (file_bytes, file_bytes))
                        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
                    except (OSError, ValueError) as exc:
                        # This is the only memory cap on the untrusted code
                        # about to be exec'd, so losing it silently means the
                        # run looks identical to a capped one.
                        #
                        # It cannot be logged: preexec_fn runs in the forked
                        # child before exec, where the logging lock may still
                        # be held by a thread that no longer exists here.
                        # os.write to fd 2 is async-signal-safe, and fd 2 is
                        # the pipe the parent reads as stderr -- so this lands
                        # in ExecutionResult.stderr.
                        os.write(
                            2,
                            f"[sandbox] memory limit not applied: {exc}\n".encode(),
                        )
                preexec_fn = _set_limits

            # 5. Execute with timeout
            t0 = time.monotonic()
            timeout_sec = limits.timeout_ms / 1000.0

            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(tmpdir),
                    env=env,
                    preexec_fn=preexec_fn,
                    # Its own process group (POSIX), so _kill reaches its children too.
                    start_new_session=not _IS_WINDOWS,
                    # Windows: CREATE_NO_WINDOW
                    creationflags=(
                        0x08000000  # CREATE_NO_WINDOW
                        if _IS_WINDOWS else 0
                    ),
                )

                async def _abort() -> None:
                    _kill(proc)
                    await proc.wait()

                try:
                    # Capped while reading: communicate() buffered everything a print
                    # loop wrote before the clip below could run.
                    outcome, stdout_bytes, stderr_bytes = await _collect(
                        proc, stdin.encode(), limits.max_output_bytes, timeout_sec, _abort,
                    )
                finally:
                    # Also when the caller stopped waiting, and for a child process
                    # the script left behind.
                    _kill(proc)
                if outcome == "timeout":
                    elapsed = int((time.monotonic() - t0) * 1000)
                    return ExecutionResult(
                        success=False,
                        stderr=f"Execution timed out after {timeout_sec}s",
                        exit_code=-1,
                        timed_out=True,
                        duration_ms=min(elapsed, limits.timeout_ms),
                    )

                elapsed = int((time.monotonic() - t0) * 1000)

                # Past the cap the job was killed, so it is not a success (as in
                # docker_runner), whatever its exit code says.
                truncated = outcome == "overflow"
                return ExecutionResult(
                    success=proc.returncode == 0 and not truncated,
                    stdout=stdout_bytes.decode("utf-8", errors="replace"),
                    stderr=stderr_bytes.decode("utf-8", errors="replace"),
                    exit_code=-1 if truncated else proc.returncode or 0,
                    timed_out=False,
                    duration_ms=elapsed,
                    truncated=truncated,
                )

            except FileNotFoundError:
                return ExecutionResult(
                    success=False,
                    stderr=f"Python interpreter not found: {self._python_path}",
                    exit_code=-1,
                )
            except Exception as exc:
                logger.error("Subprocess execution error: %s", exc)
                return ExecutionResult(
                    success=False,
                    stderr=f"Execution infrastructure error: {exc}",
                    exit_code=-1,
                )

        finally:
            # 6. Clean up tempdir
            if tmpdir and tmpdir.exists():
                import shutil
                # ignore_errors already swallows everything rmtree can raise,
                # so the try around it never caught anything -- but a failed
                # removal leaves the untrusted script on disk, which is worth
                # knowing about. Windows file locks make this a real case.
                shutil.rmtree(tmpdir, ignore_errors=True)
                if tmpdir.exists():
                    logger.warning(
                        "Sandbox tempdir not removed, untrusted code left on disk: %s",
                        tmpdir,
                    )

    async def health_check(self) -> bool:
        """Always unhealthy — this executor runs code on the API host with
        no container/network/filesystem isolation. It must never be reported
        as the approved isolated boundary, even though it can execute code."""
        return False
