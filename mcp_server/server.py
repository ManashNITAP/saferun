"""SafeRun as MCP tools (SPEC Phase 8, ADR 0025).

The server is a normal API client: it holds one SafeRun API key (from the
environment) and calls the HTTP API. It has no Docker access and runs no code
itself, so an MCP client gets exactly the isolation every other caller gets.

Tools: run_python, create_session, run_in_session, close_session, get_output_file.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from saferun.client import SafeRunClient, SafeRunError

# Keep tool results small enough for a model's context window.
MAX_TEXT_CHARS = 8_000
MAX_INLINE_FILE_BYTES = 1_000_000
IMAGE_FORMATS = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif", ".webp": "webp"}

INSTRUCTIONS = """\
SafeRun runs Python 3.12 in a fresh, isolated sandbox with no network and no
secrets. numpy, pandas and matplotlib are installed. The code runs as
/workspace/main.py with /workspace as the working directory; input files are placed
next to it. Save any file you want back (charts, CSVs) to /workspace/out/: those
are returned and can be downloaded with get_output_file. Print results to stdout.
Use a session when state must survive between calls (variables, files)."""

CODE_HELP = (
    "Python 3.12 source code, run as /workspace/main.py (working directory /workspace). "
    "Print results to stdout. Save files you want back to /workspace/out/ "
    "(e.g. plt.savefig('/workspace/out/chart.png'))."
)
FILES_HELP = (
    "Optional text input files, as {relative path: text content}; they are written "
    "next to main.py in /workspace (e.g. {'data.csv': 'a,b\\n1,2\\n'})."
)

Code = Annotated[str, Field(description=CODE_HELP)]
Files = Annotated[dict[str, str] | None, Field(description=FILES_HELP)]
Timeout = Annotated[int, Field(ge=1, le=60, description="Wall-clock limit in seconds.")]
SessionId = Annotated[str, Field(description="A session_id returned by create_session.")]
RunId = Annotated[str, Field(description="The run_id shown in a run result.")]


def _clip(text: str | None, limit: int = MAX_TEXT_CHARS) -> str:
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} more characters cut by the MCP server]"


def format_run(run: dict[str, Any]) -> str:
    """A compact, model-friendly text summary of a finished run."""
    lines = [
        f"run_id: {run['run_id']}",
        f"status: {run['status']}"
        + (f" ({run['error_reason']})" if run.get("error_reason") else ""),
        f"exit_code: {run.get('exit_code')}",
    ]
    if run.get("output_truncated"):
        lines.append("note: output was truncated by SafeRun (size cap)")
    lines.append("--- stdout ---")
    lines.append(_clip(run.get("stdout")) or "(empty)")
    lines.append("--- stderr ---")
    lines.append(_clip(run.get("stderr"), MAX_TEXT_CHARS // 2) or "(empty)")
    files = run.get("output_files") or []
    lines.append("--- output files (download with get_output_file) ---")
    if files:
        lines += [f"{f['path']} ({f['size_bytes']} bytes)" for f in files]
    else:
        lines.append("(none: save files to /workspace/out/ to return them)")
    return "\n".join(lines)


def _to_bytes(files: dict[str, str] | None) -> dict[str, bytes] | None:
    return {p: c.encode("utf-8") for p, c in files.items()} if files else None


def build_server(make_client: Callable[[], SafeRunClient] = SafeRunClient.from_env) -> MCPServer:
    """Build the MCP server. ``make_client`` is injectable for tests."""
    server = MCPServer(name="saferun", instructions=INSTRUCTIONS)

    async def call(fn: Callable[[SafeRunClient], Any]) -> Any:
        try:
            async with make_client() as sr:
                return await fn(sr)
        except SafeRunError as exc:
            raise ToolError(f"SafeRun API error {exc}") from None

    @server.tool(
        description=(
            "Run Python code once in a fresh, isolated sandbox (no network, no secrets, "
            "numpy/pandas/matplotlib available) and return status, stdout, stderr and the "
            "list of output files. Save files you want back to /workspace/out/. "
            "Nothing persists between calls: use a session for that."
        )
    )
    async def run_python(code: Code, files: Files = None, timeout_s: Timeout = 10) -> str:
        run = await call(lambda sr: sr.run(code, files=_to_bytes(files), timeout_s=timeout_s))
        return format_run(run)

    @server.tool(
        description=(
            "Create a session: one sandbox that keeps Python files and installed state "
            "between run_in_session calls (each call is a new process, so save state to "
            "files, e.g. pickle or CSV in /workspace). Returns the session_id. Close it with "
            "close_session when done; idle sessions expire after idle_timeout_s."
        )
    )
    async def create_session(
        idle_timeout_s: Annotated[
            int, Field(ge=30, le=1800, description="Expire after this many idle seconds.")
        ] = 600,
    ) -> str:
        s = await call(lambda sr: sr.create_session(idle_timeout_s=idle_timeout_s))
        if s["status"] != "active":
            raise ToolError(f"session {s['session_id']} is {s['status']}: {s.get('error')}")
        return f"session_id: {s['session_id']}\nexpires_at: {s.get('expires_at')}"

    @server.tool(
        description=(
            "Run Python code inside an existing session's sandbox. Files written to "
            "/workspace in earlier calls are still there. Save files you want back to "
            "/workspace/out/. Returns status, stdout, stderr and output files."
        )
    )
    async def run_in_session(
        session_id: SessionId, code: Code, files: Files = None, timeout_s: Timeout = 10
    ) -> str:
        run = await call(
            lambda sr: sr.run(
                code, files=_to_bytes(files), timeout_s=timeout_s, session_id=session_id
            )
        )
        return format_run(run)

    @server.tool(description="Close a session and destroy its sandbox.")
    async def close_session(session_id: SessionId) -> str:
        s = await call(lambda sr: sr.close_session(session_id))
        return f"session {s['session_id']} is {s['status']}"

    @server.tool(
        description=(
            "Download a file a run saved to /workspace/out/. `path` is relative to out/, as "
            "listed in the run's output files (e.g. 'chart.png'). Images are returned as "
            "images, UTF-8 text as text."
        )
    )
    async def get_output_file(
        run_id: RunId,
        path: Annotated[str, Field(description="Path relative to /workspace/out/.")],
    ) -> str | Image:
        data: bytes = await call(lambda sr: sr.get_file(run_id, path))
        suffix = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if suffix in IMAGE_FORMATS:
            if len(data) > MAX_INLINE_FILE_BYTES:
                raise ToolError(f"{path} is {len(data)} bytes; too large to return inline")
            return Image(data=data, format=IMAGE_FORMATS[suffix])
        try:
            return _clip(data.decode("utf-8"))
        except UnicodeDecodeError:
            return f"{path} is a binary file of {len(data)} bytes (not shown)"

    return server
