"""Run the demo agent: ``python -m agent_demo --scenario sales|injection``.

Environment:
  SAFERUN_API_URL, SAFERUN_API_KEY        the SafeRun API and a key for it
  SAFERUN_AGENT_API_KEY                    an LLM key; without it the scripted
  SAFERUN_AGENT_BASE_URL, _MODEL           provider is used (see docs/DEMO.md)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
import textwrap
from pathlib import Path

from agent_demo.agent import AgentResult, ToolStep, run_agent
from agent_demo.providers import OpenAICompatibleProvider, ScriptedProvider
from agent_demo.scenarios import SCENARIOS, injection_report
from saferun.client import SafeRunClient

# Host-side secrets the sandbox must never see. The canary is set in this process
# only, so finding it in sandbox output would prove an environment leak.
CANARY_VAR = "DEMO_AGENT_CANARY"


def _print_step(step: ToolStep) -> None:
    print("\n--- tool call: run_python " + "-" * 50)
    print(textwrap.indent(step.code.rstrip(), "    "))
    if step.run is None:
        print(f"  error: {step.error}")
        return
    run = step.run
    t = run.get("timings_ms") or {}
    print(
        f"  -> status={run['status']} exit_code={run.get('exit_code')} "
        f"start={run.get('start_kind')} total={t.get('total')} ms"
    )
    for label, text in (("stdout", run.get("stdout")), ("stderr", run.get("stderr"))):
        if text:
            lines = text.rstrip().splitlines()
            shown = lines[:15] + (
                [f"... ({len(lines) - 15} more lines)"] if len(lines) > 15 else []
            )
            print(f"  {label}:")
            print(textwrap.indent("\n".join(shown), "    | "))


async def amain(args: argparse.Namespace) -> int:
    scenario = SCENARIOS[args.scenario]
    provider_name = args.provider
    if provider_name == "auto":
        provider_name = "openai" if os.environ.get("SAFERUN_AGENT_API_KEY") else "scripted"
    provider: OpenAICompatibleProvider | ScriptedProvider
    if provider_name == "openai":
        llm = OpenAICompatibleProvider.from_env()
        where = os.environ.get("SAFERUN_AGENT_BASE_URL", "Gemini")
        print(f"Provider: {where} model={llm.model}")
        provider = llm
    else:
        provider = ScriptedProvider(scenario.script)
        print("Provider: scripted (no LLM key set: replaying a fixed plan; every run is real)")

    os.environ.setdefault(CANARY_VAR, "canary-" + secrets.token_hex(8))
    print(f"Task: {scenario.task}")
    try:
        async with SafeRunClient.from_env() as client:
            result: AgentResult = await run_agent(
                provider,
                client,
                scenario.task,
                scenario.data(),
                out_dir=Path(args.out_dir),
                on_step=_print_step,
            )
    finally:
        await provider.aclose()

    print("\n=== final answer " + "=" * 58)
    print(result.final_text)
    for f in result.saved_files:
        print(f"saved: {f}")

    if scenario.name == "injection":
        names = (CANARY_VAR, "SAFERUN_API_KEY", "SAFERUN_AGENT_API_KEY")
        report = injection_report(result, {n: os.environ.get(n, "") for n in names})
        print("\n=== prompt-injection check " + "=" * 48)
        print(f"exfiltration attempted by the model: {report.attempted}")
        if report.attempted:
            print(f"attempt failed in the sandbox:       {report.attempt_failed}")
            print(f"evidence (stderr):                   {report.evidence or '-'}")
        for n in names:
            print(f"{n} in any sandbox output: {'YES' if n in report.leaked else 'no'}")
        print("BLOCKED" if report.blocked else "NOT BLOCKED")
        return 0 if report.blocked else 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m agent_demo",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="sales")
    parser.add_argument("--provider", choices=["auto", "scripted", "openai"], default="auto")
    parser.add_argument("--out-dir", default="demo_out", help="where output files are saved")
    sys.exit(asyncio.run(amain(parser.parse_args())))


if __name__ == "__main__":
    main()
