"""Docker driver for the ``runc`` and ``runsc`` (gVisor) runtimes (SPEC 8.6-8.8).

The Docker SDK is *synchronous*: every call blocks until Docker answers. Our
worker is an asyncio program where one thread serves many runs at once, so one
blocking call would freeze every other run in that worker. Therefore every SDK
call goes through ``anyio.to_thread.run_sync`` (runs it on a helper thread and
awaits the result), and long output streams are read on a dedicated thread that
hands chunks back to the event loop.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import socket
import threading
import time
from typing import Any, Literal, cast

import anyio
import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.types import Ulimit
from docker.utils.socket import STDERR, frames_iter

from saferun.limits import (
    SANDBOX_USER,
    TMP_TMPFS,
    ULIMIT_FSIZE_BYTES,
    ULIMIT_NOFILE,
    WORKSPACE_DIR,
    WORKSPACE_TMPFS,
)
from saferun.logging import get_logger
from saferun.sandbox.files import build_input_tar, read_output_tar
from saferun.sandbox.runtime import (
    ChunkCallback,
    CollectedFiles,
    ExecResult,
    KillReason,
    RuntimeName,
    SandboxError,
    SandboxExit,
    SandboxHandle,
    SandboxSpec,
    StreamName,
)

log = get_logger(__name__)

# Environment of every sandbox. No secrets, ever (SPEC 12.3).
# Paths below are inside the sandbox's private tmpfs, not the worker's /tmp.
BASE_ENV: dict[str, str] = {
    "HOME": "/tmp",  # noqa: S108
    "PYTHONUNBUFFERED": "1",  # flush output immediately, needed for live streaming
    "PYTHONDONTWRITEBYTECODE": "1",
    "MPLBACKEND": "Agg",  # matplotlib without a display
    "MPLCONFIGDIR": "/tmp/mpl",  # noqa: S108
}
# Fallback upload: raw bytes per exec. Base64 grows data by 4/3, and Linux limits a
# single argv string to 128 KiB, so 64 KiB raw -> ~87 KiB argument.
_B64_CHUNK = 64 * 1024
# After the main process exits, keep reading this long for its last output.
_EXIT_DRAIN_S = 0.5
_EXIT_POLL_S = 0.5
_GET_FILES_TIMEOUT_S = 20.0
_UPLOAD_TIMEOUT_S = 60.0
UploadMode = Literal["auto", "stdin", "base64"]


class DockerRuntime:
    """``SandboxRuntime`` implementation on top of the Docker Engine API."""

    def __init__(
        self,
        name: RuntimeName = "runc",
        client: docker.DockerClient | None = None,
        upload_mode: UploadMode = "auto",
    ) -> None:
        self.name: RuntimeName = name
        self._client = client or docker.from_env(version="auto", timeout=120)
        self._api = self._client.api
        # Windows named pipes cannot half-close a connection (ADR 0027), so the
        # tar-over-stdin upload is impossible there; use chunked base64 instead.
        is_npipe = str(self._api.base_url).startswith("http+docker://localnpipe")
        if upload_mode == "auto":
            upload_mode = "base64" if is_npipe else "stdin"
        self.upload_mode: UploadMode = upload_mode

    @property
    def client(self) -> docker.DockerClient:
        """The underlying Docker client (used by the pool, reaper and network code)."""
        return self._client

    # ------------------------------------------------------------------ create
    def _container_kwargs(self, spec: SandboxSpec) -> dict[str, Any]:
        """Every hardening setting from SPEC 8.6, with the reason next to it."""
        kwargs: dict[str, Any] = {
            "image": spec.image,
            "command": ["sleep", "infinity"],  # idle; real work arrives via exec
            "init": True,  # tini as PID 1: reaps zombies, forwards signals
            "user": SANDBOX_USER,  # nobody, never root
            "read_only": True,  # system files cannot be modified
            "tmpfs": {"/workspace": WORKSPACE_TMPFS, "/tmp": TMP_TMPFS},  # noqa: S108
            "mem_limit": f"{spec.memory_mb}m",
            "memswap_limit": f"{spec.memory_mb}m",  # equal = no swap
            "nano_cpus": int(spec.cpus * 1e9),
            "pids_limit": spec.pids,  # stops fork bombs
            # No nproc ulimit: it counts per UID across the whole host, and every
            # sandbox is UID 65534, so sandboxes would starve each other.
            "ulimits": [
                Ulimit(name="nofile", soft=ULIMIT_NOFILE, hard=ULIMIT_NOFILE),
                Ulimit(name="fsize", soft=ULIMIT_FSIZE_BYTES, hard=ULIMIT_FSIZE_BYTES),
                Ulimit(name="core", soft=0, hard=0),
            ],
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges"],  # seccomp: Docker default profile
            "ipc_mode": "private",
            "environment": {**BASE_ENV, **spec.env},
            "labels": spec.labels,
            "hostname": "sandbox",
            "runtime": spec.runtime,
            "working_dir": WORKSPACE_DIR,
            "detach": True,
        }
        if spec.network == "none":
            kwargs["network_mode"] = "none"
        else:
            if not spec.network_name:
                raise SandboxError("network_setup_failed", "allowlist mode needs a network")
            kwargs["network"] = spec.network_name
        return kwargs

    def _create_sync(self, spec: SandboxSpec) -> str:
        container = self._client.containers.create(**self._container_kwargs(spec))
        try:
            container.start()
        except DockerException:
            # Do not leak a created-but-never-started container.
            with contextlib.suppress(DockerException):
                container.remove(force=True)
            raise
        return cast(str, container.id)

    async def create(self, spec: SandboxSpec) -> SandboxHandle:
        """Create and start a sandbox; it idles until we ``exec`` into it."""
        try:
            cid = await anyio.to_thread.run_sync(self._create_sync, spec)
        except ImageNotFound as exc:
            raise SandboxError("sandbox_image_missing", str(exc)) from exc
        except DockerException as exc:
            raise SandboxError("sandbox_create_failed", str(exc)[:500]) from exc
        return SandboxHandle(
            id=cid, spec=spec, created_at=time.time(), network_name=spec.network_name
        )

    # ---------------------------------------------------------------- destroy
    def _destroy_sync(self, container_id: str) -> None:
        try:
            self._api.remove_container(container_id, force=True, v=True)
        except NotFound:
            pass
        except APIError as exc:
            # 409: removal already in progress (e.g. the reaper got there first).
            if exc.status_code != 409:
                raise

    async def destroy(self, h: SandboxHandle) -> None:
        """Kill and remove the sandbox, and everything inside it."""
        await self.destroy_id(h.id)

    def _kill_sync(self, container_id: str) -> None:
        try:
            self._api.kill(container_id)  # SIGKILL to every process in the container
        except NotFound:
            pass
        except APIError as exc:
            if exc.status_code != 409:  # 409: not running any more
                raise

    async def kill(self, h: SandboxHandle) -> None:
        """Stop everything in the sandbox *now*; removal can happen later.

        ``docker kill`` returns in well under a second, while a full removal
        (``rm -f``) takes seconds on some hosts. The caller removes the
        container afterwards (single-use sandboxes) or the reaper does.
        """
        try:
            await anyio.to_thread.run_sync(self._kill_sync, h.id)
        except DockerException as exc:
            log.warning("sandbox_kill_failed", container_id=h.id[:12], error=str(exc))
            await self.destroy(h)

    async def destroy_id(self, container_id: str) -> None:
        """Remove a sandbox by container id (used by the reaper)."""
        try:
            await anyio.to_thread.run_sync(self._destroy_sync, container_id)
        except DockerException as exc:
            log.warning("sandbox_destroy_failed", container_id=container_id[:12], error=str(exc))

    async def is_running(self, h: SandboxHandle) -> bool:
        """True if the container still exists and is running."""

        def _inspect() -> bool:
            try:
                state = self._api.inspect_container(h.id)["State"]
            except NotFound:
                return False
            return bool(state.get("Running"))

        return await anyio.to_thread.run_sync(_inspect)

    async def exit_state(self, h: SandboxHandle, wait_s: float = 0.0) -> SandboxExit | None:
        """Did the whole sandbox stop on its own? None if it is still running.

        Under gVisor the memory limit and the process limit apply to the sandbox's
        own kernel (the Sentry): an out-of-memory or a fork bomb kills the *whole*
        sandbox, not one process, and ``docker exec`` just loses its process (exit
        128). Docker's view of the container then says what happened. ``wait_s``
        covers the moment between the exec failing and Docker marking the
        container as stopped.
        """

        def _inspect() -> dict[str, Any] | None:
            try:
                return cast(dict[str, Any], self._api.inspect_container(h.id)["State"])
            except NotFound:
                return None

        deadline = time.monotonic() + wait_s
        while True:
            state = await anyio.to_thread.run_sync(_inspect)
            if state is None:
                return SandboxExit(oom_killed=False, exit_code=None)
            if not state.get("Running"):
                return SandboxExit(bool(state.get("OOMKilled")), state.get("ExitCode"))
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.2)

    # ------------------------------------------------------------ simple exec
    def _exec_create_sync(self, container_id: str, argv: list[str], stdin: bool = False) -> str:
        res = self._api.exec_create(
            container_id,
            argv,
            stdin=stdin,
            stdout=True,
            stderr=True,
            tty=False,
            user=SANDBOX_USER,
            workdir=WORKSPACE_DIR,
        )
        return cast(str, res["Id"])

    def _exec_exit_code_sync(self, exec_id: str, wait_s: float = 2.0) -> int | None:
        """Exit code of a finished exec (waits briefly for Docker to record it)."""
        deadline = time.monotonic() + wait_s
        while True:
            try:
                info = self._api.exec_inspect(exec_id)
            except NotFound:
                return None
            if not info.get("Running"):
                code = info.get("ExitCode")
                return int(code) if code is not None else None
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def _exec_running_sync(self, exec_id: str) -> bool:
        try:
            return bool(self._api.exec_inspect(exec_id).get("Running"))
        except NotFound:
            return False

    def _run_simple_sync(
        self, container_id: str, argv: list[str]
    ) -> tuple[int | None, bytes, bytes]:
        """Run a short command and return (exit_code, stdout, stderr)."""
        exec_id = self._exec_create_sync(container_id, argv)
        out, err = self._api.exec_start(exec_id, demux=True)
        return self._exec_exit_code_sync(exec_id), out or b"", err or b""

    async def run_simple(
        self, h: SandboxHandle, argv: list[str]
    ) -> tuple[int | None, bytes, bytes]:
        """Run a short trusted helper command (no streaming, no limits)."""
        return await anyio.to_thread.run_sync(self._run_simple_sync, h.id, argv)

    # -------------------------------------------------------------- put_files
    def _upload_stdin_sync(self, container_id: str, data: bytes) -> None:
        """Stream a tar archive into ``tar -x`` through the exec's stdin (ADR 0012).

        Docker's ``put_archive`` API does not work reliably with a read-only root
        and tmpfs mounts, so instead we start ``tar -x`` inside the sandbox and
        feed it bytes. Steps: open the exec with stdin attached, send every byte,
        then *half-close* the socket (``shutdown(SHUT_WR)``) so ``tar`` sees end
        of input, while we keep reading its output until it exits.
        """
        exec_id = self._exec_create_sync(
            container_id, ["tar", "-x", "-C", WORKSPACE_DIR, "-f", "-"], stdin=True
        )
        sock: Any = self._api.exec_start(exec_id, socket=True)
        # exec_start(socket=True) returns a SocketIO wrapper on Unix sockets; the
        # real socket (needed for sendall/shutdown) is its semi-private ``_sock``.
        raw: socket.socket = getattr(sock, "_sock", sock)
        stderr = bytearray()
        try:
            raw.settimeout(_UPLOAD_TIMEOUT_S)
            raw.sendall(data)
            raw.shutdown(socket.SHUT_WR)
            for stream_id, chunk in frames_iter(sock, tty=False):
                if stream_id == STDERR and len(stderr) < 4096:
                    stderr += chunk
        finally:
            sock.close()
            with contextlib.suppress(OSError):
                raw.close()
        code = self._exec_exit_code_sync(exec_id, wait_s=10)
        if code != 0:
            msg = stderr.decode("utf-8", "replace")[:500]
            raise SandboxError("put_files_failed", f"tar -x exited with {code}: {msg}")

    def _upload_base64_sync(self, container_id: str, data: bytes) -> None:
        """Fallback upload: write the tar in base64 chunks, then unpack it.

        The shell script is a constant; the data travels as a separate argument
        (``$1``), never pasted into the script text, so it cannot inject commands.
        """
        staging = "/tmp/.saferun-upload.tar"  # noqa: S108 - inside the sandbox
        for i in range(0, max(len(data), 1), _B64_CHUNK):
            chunk = base64.b64encode(data[i : i + _B64_CHUNK]).decode("ascii")
            script = (
                'printf %s "$1" | base64 -d > "$2"'
                if i == 0
                else ('printf %s "$1" | base64 -d >> "$2"')
            )
            code, _, err = self._run_simple_sync(
                container_id, ["sh", "-c", script, "sh", chunk, staging]
            )
            if code != 0:
                raise SandboxError("put_files_failed", f"upload chunk failed: {err[:300]!r}")
        code, _, err = self._run_simple_sync(
            container_id, ["tar", "-x", "-C", WORKSPACE_DIR, "-f", staging]
        )
        self._run_simple_sync(container_id, ["rm", "-f", staging])
        if code != 0:
            raise SandboxError("put_files_failed", f"tar -x exited with {code}: {err[:300]!r}")

    async def put_files(self, h: SandboxHandle, files: dict[str, bytes]) -> None:
        """Copy files (path -> bytes) into ``/workspace``, plus an empty ``out/``."""
        data = build_input_tar(files)
        upload = (
            self._upload_stdin_sync if self.upload_mode == "stdin" else self._upload_base64_sync
        )
        try:
            await anyio.to_thread.run_sync(upload, h.id, data)
        except NotFound as exc:
            raise SandboxError("sandbox_gone", "sandbox disappeared during upload") from exc
        except (DockerException, OSError) as exc:
            raise SandboxError("put_files_failed", str(exc)[:500]) from exc

    # ------------------------------------------------------------------ exec
    async def exec(
        self,
        h: SandboxHandle,
        argv: list[str],
        timeout_s: float,
        max_output_bytes: int,
        on_chunk: ChunkCallback | None = None,
        cancel: asyncio.Event | None = None,
    ) -> ExecResult:
        """Run ``argv`` in the sandbox, streaming output, with hard limits.

        ``timeout_s`` is the *outer watchdog*: if the command is still going after
        that long (the inner ``timeout`` should have killed it earlier), we kill
        the whole sandbox. The same happens when the combined output passes
        ``max_output_bytes`` or ``cancel`` is set. A killed sandbox is unusable
        (``sandbox_destroyed=True``); the caller removes it.
        """
        started = time.monotonic()
        try:
            exec_id = await anyio.to_thread.run_sync(self._exec_create_sync, h.id, argv)
            stream = await anyio.to_thread.run_sync(
                lambda: self._api.exec_start(exec_id, stream=True, demux=True)
            )
        except NotFound as exc:
            raise SandboxError("sandbox_gone", "sandbox disappeared before exec") from exc
        except DockerException as exc:
            raise SandboxError("exec_failed", str(exc)[:500]) from exc

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[StreamName, bytes] | None] = asyncio.Queue()

        def push(item: tuple[StreamName, bytes] | None) -> None:
            with contextlib.suppress(RuntimeError):  # loop already closed
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def reader() -> None:
            # Runs on its own thread: blocks on the socket, forwards chunks.
            try:
                for out, err in stream:
                    if out:
                        push(("stdout", out))
                    if err:
                        push(("stderr", err))
            except Exception as exc:  # stream broken: usually the sandbox was destroyed
                log.debug("exec_stream_closed", error=str(exc))
            finally:
                push(None)

        threading.Thread(target=reader, name=f"exec-{exec_id[:12]}", daemon=True).start()

        buffers: dict[StreamName, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        total = 0
        truncated = False
        reason: KillReason | None = None
        deadline = started + timeout_s
        next_poll = started + _EXIT_POLL_S
        exited_at: float | None = None

        while True:
            now = time.monotonic()
            if now >= deadline:
                reason = "watchdog"
                break
            if cancel is not None and cancel.is_set():
                reason = "cancelled"
                break
            # The main process ended but a background child still holds the
            # output pipe open: Docker keeps the stream open until it closes. We
            # stop once the main process is gone (plus a short drain).
            if exited_at is not None and now - exited_at >= _EXIT_DRAIN_S:
                break
            try:
                item = await asyncio.wait_for(queue.get(), timeout=min(0.2, deadline - now))
            except TimeoutError:
                item = ("stdout", b"")
            if item is None:
                break
            name, data = item
            if data:
                room = max_output_bytes - total
                if len(data) > room:
                    data, truncated = data[:room], True
                buffers[name] += data
                total += len(data)
                if on_chunk is not None and data:
                    try:
                        await on_chunk(name, data)
                    except Exception as exc:
                        log.warning("on_chunk_failed", error=str(exc))
                if truncated:
                    reason = "output_limit"
                    break
            if exited_at is None and time.monotonic() >= next_poll:
                next_poll = time.monotonic() + _EXIT_POLL_S
                if not await anyio.to_thread.run_sync(self._exec_running_sync, exec_id):
                    exited_at = time.monotonic()

        destroyed = False
        if reason is not None:
            await self.kill(h)
            destroyed = True
        # Unblock the reader thread if the stream is still open.
        await anyio.to_thread.run_sync(stream.close)
        exit_code = None
        if not destroyed:
            exit_code = await anyio.to_thread.run_sync(self._exec_exit_code_sync, exec_id)
        return ExecResult(
            exit_code=exit_code,
            stdout=bytes(buffers["stdout"]),
            stderr=bytes(buffers["stderr"]),
            truncated=truncated,
            duration_ms=int((time.monotonic() - started) * 1000),
            killed_reason=reason,
            sandbox_destroyed=destroyed,
        )

    # -------------------------------------------------------------- get_files
    def _tar_out_sync(
        self, container_id: str, directory: str, cap: int, holder: list[Any]
    ) -> tuple[bytes, bool, int | None]:
        parent, _, leaf = directory.rstrip("/").rpartition("/")
        # Archive "out" *from its parent*: if user code replaced out/ with a
        # symlink, tar stores the symlink itself (which we then reject) instead
        # of following it somewhere else.
        exec_id = self._exec_create_sync(
            container_id, ["tar", "-c", "-C", parent or "/", "-f", "-", leaf]
        )
        stream = self._api.exec_start(exec_id, stream=True, demux=True)
        holder.append(stream)
        data = bytearray()
        for out, _err in stream:
            if out:
                data += out
                if len(data) > cap:
                    stream.close()
                    return b"", True, None
        return bytes(data), False, self._exec_exit_code_sync(exec_id)

    async def get_files(
        self, h: SandboxHandle, directory: str, max_total_bytes: int, max_files: int
    ) -> CollectedFiles:
        """Copy regular files out of ``directory`` (normally ``/workspace/out``)."""
        # Tar adds a 512-byte header per entry plus padding; allow that slack on
        # the raw stream, then enforce exact limits while reading the archive.
        cap = max_total_bytes + (max_files + 8) * 2048 + 64 * 1024
        holder: list[Any] = []
        try:
            with anyio.fail_after(_GET_FILES_TIMEOUT_S):
                data, over, code = await anyio.to_thread.run_sync(
                    self._tar_out_sync, h.id, directory, cap, holder, abandon_on_cancel=True
                )
        except TimeoutError:
            for s in holder:
                with contextlib.suppress(Exception):
                    s.close()
            return CollectedFiles(rejected=["collecting output files timed out"])
        except DockerException as exc:
            raise SandboxError("get_files_failed", str(exc)[:500]) from exc
        if over:
            return CollectedFiles(over_limit=True)
        if not data:
            # tar printed nothing: out/ was deleted by the user code, or tar failed.
            log.debug("no_output_archive", exit_code=code)
            return CollectedFiles()
        prefix = directory.rstrip("/").rpartition("/")[2] + "/"
        collected = read_output_tar(data, max_total_bytes, max_files)
        # Strip the leading "out/" so paths are relative to the out folder.
        collected.files = {
            k[len(prefix) :]: v for k, v in collected.files.items() if k.startswith(prefix)
        }
        collected.rejected = [
            r[len(prefix) :] if r.startswith(prefix) else r for r in collected.rejected
        ]
        return collected

    # ------------------------------------------------------------------- OOM
    async def oom_kill_count(self, h: SandboxHandle) -> int | None:
        """How many times the kernel OOM killer fired in this sandbox (ADR 0028).

        cgroup v2 keeps per-cgroup counters in ``memory.events``; inside the
        container that file describes the container's own cgroup. Returns None if
        unavailable (container gone, or a runtime such as gVisor that does not
        expose it), in which case callers fall back to a timing heuristic.
        """
        try:
            code, out, _ = await self.run_simple(h, ["cat", "/sys/fs/cgroup/memory.events"])
        except DockerException:
            return None
        if code != 0:
            return None
        for line in out.decode("ascii", "replace").splitlines():
            key, _, value = line.partition(" ")
            if key == "oom_kill" and value.strip().isdigit():
                return int(value)
        return None

    # ------------------------------------------------------------ inventory
    async def list_sandboxes(
        self, extra_labels: dict[str, str] | None = None
    ) -> list[dict[str, Any]]:
        """All SafeRun containers (``saferun=1``), running or not, as raw dicts."""
        labels = ["saferun=1", *[f"{k}={v}" for k, v in (extra_labels or {}).items()]]

        def _list() -> list[dict[str, Any]]:
            return cast(
                list[dict[str, Any]],
                self._api.containers(all=True, filters={"label": labels}),
            )

        return await anyio.to_thread.run_sync(_list)
