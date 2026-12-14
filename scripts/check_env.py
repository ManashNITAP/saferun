"""Check that this machine can run SafeRun, and print clear fixes when it cannot.

Usage:  uv run python scripts/check_env.py [--require-runsc]

Exit code 0 when every required check passes. Optional checks (gVisor) print a
warning but do not fail unless ``--require-runsc`` is given.
"""

from __future__ import annotations

import argparse
import platform
import shutil
import sys
from dataclasses import dataclass

import docker
from docker.errors import DockerException, ImageNotFound

SANDBOX_IMAGE = "saferun/sandbox-python:latest"
MIN_FREE_GB = 5.0


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    required: bool = True


def check_python() -> Check:
    ok = sys.version_info[:2] == (3, 12)
    return Check(
        "Python 3.12",
        ok,
        platform.python_version(),
        "Install Python 3.12 or let uv provide it: `uv python install 3.12`.",
    )


def check_docker(require_runsc: bool) -> list[Check]:
    checks: list[Check] = []
    try:
        client = docker.from_env(version="auto")
        info = client.info()
        version = client.version()
    except DockerException as exc:
        return [
            Check(
                "Docker reachable",
                False,
                str(exc).splitlines()[0][:160],
                "Start Docker (Docker Desktop on Windows/macOS, `sudo systemctl start docker` "
                "on Linux) and make sure your user can talk to it.",
            )
        ]

    checks.append(Check("Docker reachable", True, f"engine {version.get('Version')}"))
    cgroup = str(info.get("CgroupVersion", "?"))
    checks.append(
        Check(
            "cgroup v2",
            cgroup == "2",
            f"cgroup v{cgroup}, driver {info.get('CgroupDriver')}",
            "SafeRun relies on cgroup v2 for memory/pids accounting. Use a recent Linux "
            "kernel / Docker Desktop.",
        )
    )
    runtimes = sorted((info.get("Runtimes") or {}).keys())
    checks.append(Check("runc runtime", "runc" in runtimes, ", ".join(runtimes)))
    has_runsc = "runsc" in runtimes
    checks.append(
        Check(
            "gVisor (runsc) runtime",
            has_runsc,
            "registered" if has_runsc else "not registered",
            "Optional until Phase 6. Install gVisor in a Linux Docker Engine (see "
            "docs/SETUP.md), then verify: `docker run --rm --runtime=runsc hello-world`.",
            required=require_runsc,
        )
    )
    try:
        image = client.images.get(SANDBOX_IMAGE)
        size_mb = (image.attrs.get("Size") or 0) / 1e6
        checks.append(Check("Sandbox image", True, f"{SANDBOX_IMAGE} ({size_mb:.0f} MB)"))
    except ImageNotFound:
        checks.append(
            Check(
                "Sandbox image",
                False,
                "missing",
                f"docker build -t {SANDBOX_IMAGE} images/sandbox-python",
            )
        )
    return checks


def check_disk() -> Check:
    free_gb = shutil.disk_usage(".").free / 1e9
    return Check(
        "Free disk space",
        free_gb >= MIN_FREE_GB,
        f"{free_gb:.1f} GB free",
        f"Free at least {MIN_FREE_GB:.0f} GB (images + database + blobs).",
    )


def check_tool(name: str, fix: str) -> Check:
    path = shutil.which(name)
    return Check(f"`{name}` on PATH", path is not None, path or "not found", fix, required=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-runsc", action="store_true")
    args = parser.parse_args()

    checks = [check_python(), *check_docker(args.require_runsc), check_disk()]
    checks.append(check_tool("uv", "https://docs.astral.sh/uv/getting-started/installation/"))

    failed_required = False
    print(f"SafeRun environment check on {platform.system()} {platform.release()}\n")
    for c in checks:
        mark = "OK  " if c.ok else ("FAIL" if c.required else "WARN")
        print(f"[{mark}] {c.name}: {c.detail}")
        if not c.ok and c.fix:
            print(f"       fix: {c.fix}")
        failed_required |= (not c.ok) and c.required
    print("\nAll required checks passed." if not failed_required else "\nSome checks failed.")
    return 1 if failed_required else 0


if __name__ == "__main__":
    raise SystemExit(main())
