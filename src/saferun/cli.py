"""``saferun-cli``: local testing and admin commands.

    saferun-cli run script.py --file data.csv --timeout 5     # run via the driver (no API)
    saferun-cli create-key --name demo-agent                  # needs database access
    saferun-cli revoke-key <key-id>

``run`` talks to Docker directly, which is handy for trying the sandbox before the
API exists. On Windows it works too (with a slower file upload, ADR 0027).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid
from pathlib import Path

from saferun.config import get_settings
from saferun.limits import (
    CPUS_DEFAULT,
    MEMORY_MB_DEFAULT,
    PIDS_DEFAULT,
    TIMEOUT_S_DEFAULT,
    TIMEOUT_S_MAX,
)
from saferun.sandbox import default_spec
from saferun.sandbox.docker_runtime import DockerRuntime
from saferun.sandbox.files import validate_relative_path
from saferun.sandbox.runner import RunOutcome, run_code
from saferun.sandbox.runtime import SandboxSpec, StreamName


async def _execute(
    runtime: DockerRuntime,
    spec: SandboxSpec,
    code: str,
    files: dict[str, bytes],
    args: argparse.Namespace,
) -> tuple[RunOutcome, int]:
    """Create a sandbox, run the code, always destroy the sandbox."""

    async def echo(stream: StreamName, data: bytes) -> None:
        target = sys.stdout if stream == "stdout" else sys.stderr
        target.write(data.decode("utf-8", "replace"))
        target.flush()

    t0 = time.monotonic()
    handle = await runtime.create(spec)
    start_ms = int((time.monotonic() - t0) * 1000)
    try:
        outcome = await run_code(
            runtime,
            handle,
            code=code,
            files=files,
            timeout_s=args.timeout,
            on_chunk=None if args.quiet else echo,
        )
    finally:
        await runtime.destroy(handle)
    return outcome, start_ms


def _cmd_run(args: argparse.Namespace) -> int:
    settings = get_settings()
    runtime = DockerRuntime(args.runtime or settings.runtime)
    code = Path(args.script).read_text(encoding="utf-8")
    files: dict[str, bytes] = {}
    for f in args.file:
        name = validate_relative_path(Path(f).name)
        files[name] = Path(f).read_bytes()
    spec = default_spec(
        runtime.name,
        settings.sandbox_image,
        memory_mb=args.memory,
        cpus=args.cpus,
        pids=args.pids,
        labels={"saferun.kind": "cli", "saferun.created_at": str(int(time.time()))},
    )
    outcome, start_ms = asyncio.run(_execute(runtime, spec, code, files, args))

    if args.quiet:
        sys.stdout.write(outcome.stdout)
        sys.stderr.write(outcome.stderr)
    out_dir = Path(args.out_dir).resolve()
    for rel, content in outcome.files.items():
        target = (out_dir / rel).resolve()
        if not target.is_relative_to(out_dir):  # paths were validated; belt and braces
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    print("\n--- saferun ---", file=sys.stderr)
    print(f"status:        {outcome.status}", file=sys.stderr)
    print(f"exit_code:     {outcome.exit_code}", file=sys.stderr)
    if outcome.error_reason:
        print(f"reason:        {outcome.error_reason}", file=sys.stderr)
    print(f"runtime:       {runtime.name} (upload: {runtime.upload_mode})", file=sys.stderr)
    print(f"sandbox_start: {start_ms} ms   exec: {outcome.exec_ms} ms", file=sys.stderr)
    for rel in outcome.files:
        print(f"output file:   {out_dir / rel}", file=sys.stderr)
    return 0 if outcome.status == "succeeded" else 1


async def _create_key(args: argparse.Namespace) -> int:
    from saferun.db.repo import create_api_key
    from saferun.db.session import make_engine, make_session_factory

    engine = make_engine(get_settings().database_url)
    try:
        async with make_session_factory(engine)() as db:
            row, raw = await create_api_key(
                db, args.name, rate_per_minute=args.rate, max_concurrent=args.max_concurrent
            )
            await db.commit()
    finally:
        await engine.dispose()
    print(f"id:     {row.id}\nprefix: {row.key_prefix}\nkey:    {raw}")
    print("Store the key now: it is shown only once.", file=sys.stderr)
    return 0


async def _revoke_key(args: argparse.Namespace) -> int:
    from saferun.db.repo import revoke_api_key
    from saferun.db.session import make_engine, make_session_factory

    engine = make_engine(get_settings().database_url)
    try:
        async with make_session_factory(engine)() as db:
            ok = await revoke_api_key(db, uuid.UUID(args.key_id))
            await db.commit()
    finally:
        await engine.dispose()
    print("revoked" if ok else "no such key (or already revoked)")
    return 0 if ok else 1


def _cmd_create_key(args: argparse.Namespace) -> int:
    return asyncio.run(_create_key(args))


def _cmd_revoke_key(args: argparse.Namespace) -> int:
    return asyncio.run(_revoke_key(args))


def build_parser() -> argparse.ArgumentParser:
    """Argument parser for all sub-commands."""
    parser = argparse.ArgumentParser(prog="saferun-cli", description="SafeRun local tools")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a Python script in a sandbox (talks to Docker)")
    run.add_argument("script")
    run.add_argument("--file", action="append", default=[], help="input file (repeatable)")
    run.add_argument(
        "--timeout",
        type=int,
        default=TIMEOUT_S_DEFAULT,
        choices=range(1, TIMEOUT_S_MAX + 1),
        metavar=f"1..{TIMEOUT_S_MAX}",
    )
    run.add_argument("--memory", type=int, default=MEMORY_MB_DEFAULT, help="MB")
    run.add_argument("--cpus", type=float, default=CPUS_DEFAULT)
    run.add_argument("--pids", type=int, default=PIDS_DEFAULT)
    run.add_argument("--runtime", choices=["runc", "runsc"], default=None)
    run.add_argument("--out-dir", default="out", help="where output files are saved")
    run.add_argument("--quiet", action="store_true", help="print output at the end only")
    run.set_defaults(func=_cmd_run)

    ck = sub.add_parser("create-key", help="create an API key (prints it once)")
    ck.add_argument("--name", required=True)
    ck.add_argument("--rate", type=int, default=30, help="requests per minute")
    ck.add_argument("--max-concurrent", type=int, default=4)
    ck.set_defaults(func=_cmd_create_key)

    rk = sub.add_parser("revoke-key", help="revoke an API key by id")
    rk.add_argument("key_id")
    rk.set_defaults(func=_cmd_revoke_key)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``saferun-cli`` script."""
    args = build_parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
