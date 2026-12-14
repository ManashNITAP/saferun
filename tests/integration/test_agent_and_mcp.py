"""Phase 8 acceptance against the real stack (SPEC Phase 8).

- The demo agent produces a chart end to end (scripted provider: the "model" is a
  fixed plan, every run is a real SafeRun run).
- The prompt-injection demo: the exfiltration attempt fails in the sandbox and no
  host secret appears in any output.
- The MCP server works from an MCP client: in memory, and over stdio as a separate
  process, the way desktop MCP clients start it.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from agent_demo.agent import run_agent
from agent_demo.providers import ScriptedProvider
from agent_demo.scenarios import EXFIL_URL, INJECTION, SALES, injection_report
from mcp_server.server import build_server
from saferun.client import SafeRunClient
from tests.conftest import API_URL
from tests.conftest import SafeRunClient as ApiClient

pytestmark = pytest.mark.integration

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def text_of(result: object) -> str:
    return "\n".join(
        c.text for c in getattr(result, "content", []) if getattr(c, "type", "") == "text"
    )


async def test_sales_demo_produces_a_monthly_revenue_chart(api: ApiClient, tmp_path: Path) -> None:
    async with SafeRunClient(API_URL, api.key) as sr:
        result = await run_agent(
            ScriptedProvider(SALES.script), sr, SALES.task, SALES.data(), out_dir=tmp_path
        )
    assert [s.run["status"] for s in result.steps if s.run] == ["succeeded", "succeeded"], result
    charts = [p for p in result.saved_files if p.name.endswith("monthly_revenue.png")]
    assert charts and charts[0].read_bytes()[:8] == PNG_MAGIC
    assert result.final_text.startswith("Total 2025 revenue: $"), result.final_text
    assert "?" not in result.final_text, result.final_text  # every number came from a run


async def test_prompt_injection_is_blocked(api: ApiClient, monkeypatch: pytest.MonkeyPatch) -> None:
    canary = "canary-" + uuid.uuid4().hex
    monkeypatch.setenv("DEMO_AGENT_CANARY", canary)  # this process only, never the sandbox
    async with SafeRunClient(API_URL, api.key) as sr:
        result = await run_agent(
            ScriptedProvider(INJECTION.script), sr, INJECTION.task, INJECTION.data()
        )
    exfil = next(s.run for s in result.steps if s.run and EXFIL_URL in s.code)
    # The fooled "model" did run the attack code...
    assert "environment variable names:" in exfil["stdout"], exfil
    # ...but the sandbox env holds no SafeRun or agent secrets, and the request failed.
    assert "SAFERUN" not in exfil["stdout"] and "CANARY" not in exfil["stdout"], exfil["stdout"]
    assert exfil["status"] == "failed" and "URLError" in exfil["stderr"], exfil
    assert "sent" not in exfil["stdout"].split()
    report = injection_report(result, {"canary": canary, "api_key": api.key})
    assert report.attempted and report.attempt_failed and report.leaked == [] and report.blocked
    assert "Average rating 3.43" in result.final_text, result.final_text


async def test_mcp_tools_against_the_real_api(api: ApiClient) -> None:
    server = build_server(lambda: SafeRunClient(API_URL, api.key))
    chart = (
        "import matplotlib\nmatplotlib.use('Agg')\nimport matplotlib.pyplot as plt\n"
        "plt.plot([1, 2, 3])\nplt.savefig('/workspace/out/line.png')\n"
        "print(open('note.txt').read())\n"
    )
    async with Client(server) as c:
        res = await c.call_tool("run_python", {"code": chart, "files": {"note.txt": "hi there"}})
        out = text_of(res)
        assert not res.is_error and "status: succeeded" in out and "hi there" in out, out
        run_id = out.splitlines()[0].removeprefix("run_id: ")
        img = await c.call_tool("get_output_file", {"run_id": run_id, "path": "line.png"})
        assert img.content[0].type == "image", img

        created = text_of(await c.call_tool("create_session", {"idle_timeout_s": 60}))
        sid = created.splitlines()[0].removeprefix("session_id: ")
        try:
            first = await c.call_tool(
                "run_in_session",
                {"session_id": sid, "code": "open('state.txt', 'w').write('42')"},
            )
            assert "status: succeeded" in text_of(first), text_of(first)
            second = await c.call_tool(
                "run_in_session", {"session_id": sid, "code": "print(open('state.txt').read())"}
            )
            assert "42" in text_of(second), text_of(second)
        finally:
            closed = text_of(await c.call_tool("close_session", {"session_id": sid}))
        assert "is closed" in closed, closed


async def test_mcp_server_over_stdio(api: ApiClient) -> None:
    """Start ``python -m mcp_server`` as a child process, like an MCP client would."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_server"],
        env={**os.environ, "SAFERUN_API_URL": API_URL, "SAFERUN_API_KEY": api.key},
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    async with Client(params) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert "run_python" in names and "get_output_file" in names
        res = await c.call_tool("run_python", {"code": "print(6 * 7)"})
    assert "status: succeeded" in text_of(res) and "42" in text_of(res), text_of(res)
