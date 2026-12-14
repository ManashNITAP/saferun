"""Benchmarks (SPEC 9.6): measure a running SafeRun stack and write real numbers.

    docker compose --profile test run --rm tests \
        python scripts/bench.py --iterations 30 --out docs/benchmarks

Writes ``<out>/results-<runtime>.json`` (summaries and every sample, in the order
measured) and prints a Markdown table.
``docs/BENCHMARKS.md`` quotes these files; nothing in it is typed in by hand.

Cases (each ``--iterations`` times, sequential, so cases do not disturb each other):

* ``e2e_hello_warm``: client-side wall time of ``POST /v1/runs`` with ``wait=true``
  for ``print('hello')`` with the default profile (served from the warm pool).
* ``start_warm`` / ``start_cold``: ``timings_ms.sandbox_start`` reported by the
  worker. Warm runs use the default profile; cold runs ask for 512 MB, which the
  pool cannot serve. Warm iterations wait until the pool has refilled, and only
  runs that really were warm are counted as warm.
* ``cpu_sieve``: ``timings_ms.exec`` of a pure-Python prime sieve.
* ``syscall_files``: ``timings_ms.exec`` of creating, reading and deleting 5,000
  small files (lots of syscalls: this is where gVisor is expected to cost more).

The runtime (runc or runsc) is whatever the stack's workers use
(``SAFERUN_RUNTIME``); each result records the runtime the worker reported.

``--report DIR`` prints the runc vs runsc table from ``DIR/results-*.json`` without
running anything; a runtime without a results file shows "not measured".
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

API = os.environ.get("SAFERUN_TEST_API_URL", "http://127.0.0.1:8000")
ADMIN = os.environ.get("SAFERUN_ADMIN_TOKEN", "")

SIEVE = """
def primes(n):
    sieve = bytearray([1]) * (n + 1)
    sieve[0:2] = b'\\x00\\x00'
    for i in range(2, int(n ** 0.5) + 1):
        if sieve[i]:
            sieve[i * i :: i] = bytearray(len(sieve[i * i :: i]))
    return sum(sieve)
total = 0
for _ in range(5):
    total += primes(2_000_000)
print(total)
"""

FILES = """
import os
os.makedirs('/workspace/f', exist_ok=True)
for i in range(5000):
    with open(f'/workspace/f/{i}.txt', 'w') as fh:
        fh.write('x' * 100)
n = 0
for i in range(5000):
    with open(f'/workspace/f/{i}.txt') as fh:
        n += len(fh.read())
for i in range(5000):
    os.remove(f'/workspace/f/{i}.txt')
print(n)
"""


def pct(values: list[float], p: float) -> float:
    """Nearest-rank percentile (no interpolation): an actually observed value."""
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(p / 100 * len(ordered)) - 1))
    return ordered[k]


def summary(values: list[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50": pct(values, 50),
        "p95": pct(values, 95),
        "mean": round(statistics.fmean(values), 1),
        "min": min(values),
        "max": max(values),
        "samples": values,  # in the order measured
    }


class Bench:
    def __init__(self, iterations: int) -> None:
        self.iterations = iterations
        r = httpx.post(
            f"{API}/v1/admin/api-keys",
            json={
                "name": f"bench-{uuid.uuid4().hex[:6]}",
                "rate_per_minute": 10_000,
                "max_concurrent": 10,
            },
            headers={"X-Admin-Token": ADMIN},
            timeout=30,
        )
        r.raise_for_status()
        self.http = httpx.Client(
            base_url=API, headers={"Authorization": f"Bearer {r.json()['key']}"}, timeout=180
        )
        self.runtime_seen: set[str] = set()

    def run(self, code: str, **body: Any) -> tuple[float, dict[str, Any]]:
        t0 = time.perf_counter()
        r = self.http.post("/v1/runs", json={"code": code, "wait": True, **body})
        wall_ms = (time.perf_counter() - t0) * 1000
        r.raise_for_status()
        run: dict[str, Any] = r.json()
        if run.get("status") != "succeeded":
            raise RuntimeError(f"benchmark run failed: {run.get('status')} {run.get('stderr')}")
        self.runtime_seen.add(str(run["runtime"]))
        return wall_ms, run

    def pool_ready(self, minimum: int = 3, timeout: float = 120) -> None:
        """Wait until the warm pools hold at least ``minimum`` sandboxes."""
        try:
            import docker  # only available where the Docker socket is

            client = docker.from_env(version="auto")
        except Exception:
            time.sleep(3)
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pool = client.api.containers(filters={"label": ["saferun=1", "saferun.kind=pool"]})
            if len(pool) >= minimum:
                return
            time.sleep(0.5)

    def case_warm(self) -> tuple[list[float], list[float], list[dict[str, Any]], int]:
        """Returns client wall times, sandbox start times, the server's phase timings
        of each counted run (to explain the tail), and how many runs fell back to cold."""
        e2e, start, phases, cold_fallbacks = [], [], [], 0
        self.run("print('warmup')")
        for _ in range(self.iterations):
            self.pool_ready()
            wall, run = self.run("print('hello')")
            if run["start_kind"] != "warm":
                cold_fallbacks += 1
                continue
            e2e.append(round(wall, 1))
            start.append(float(run["timings_ms"]["sandbox_start"]))
            phases.append(run["timings_ms"])
        return e2e, start, phases, cold_fallbacks

    def case_cold(self) -> list[float]:
        out = []
        for _ in range(self.iterations):
            _, run = self.run("print('hello')", memory_mb=512)
            assert run["start_kind"] == "cold"
            out.append(float(run["timings_ms"]["sandbox_start"]))
        return out

    def case_exec(self, code: str, timeout_s: int) -> list[float]:
        out = []
        for _ in range(self.iterations):
            self.pool_ready()
            _, run = self.run(code, timeout_s=timeout_s)
            out.append(float(run["timings_ms"]["exec"]))
        return out


def _cpu_model() -> str:
    """From /proc/cpuinfo (inside a container this is the host's or VM's CPU)."""
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def machine_info() -> dict[str, Any]:
    info: dict[str, Any] = {
        "python": platform.python_version(),
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cpu_model": _cpu_model(),
    }
    try:
        import docker

        d = docker.from_env(version="auto").info()
        info.update(
            docker_version=d.get("ServerVersion"),
            os=d.get("OperatingSystem"),
            kernel=d.get("KernelVersion"),
            cpus=d.get("NCPU"),
            memory_gib=round(d.get("MemTotal", 0) / 2**30, 1),
            cgroup=d.get("CgroupVersion"),
            runtimes=sorted((d.get("Runtimes") or {}).keys()),
        )
    except Exception as exc:
        info["docker"] = f"unavailable: {exc}"
    return info


CASES = {
    "start_warm": "sandbox start, warm (pool)",
    "start_cold": "sandbox start, cold",
    "e2e_hello_warm": "end to end `POST /v1/runs?wait=true`, hello world, warm",
    "cpu_sieve": "CPU-bound: prime sieve (exec)",
    "syscall_files": "syscall-heavy: 5,000 files (exec)",
}


def report(directory: Path) -> str:
    """Markdown table comparing runtimes, straight from the results files."""
    results = {}
    for rt in ("runc", "runsc"):
        f = directory / f"results-{rt}.json"
        if f.exists():
            results[rt] = json.loads(f.read_text(encoding="utf-8"))
    lines = [
        "| case | runc p50 | runc p95 | runsc p50 | runsc p95 |",
        "|---|---|---|---|---|",
    ]
    for case, label in CASES.items():
        cells = []
        for rt in ("runc", "runsc"):
            s = results.get(rt, {}).get(case)
            cells += [f"{s['p50']:,.0f} ms", f"{s['p95']:,.0f} ms"] if s else ["not measured"] * 2
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    for rt, r in results.items():
        m = r["machine"]
        lines.append(
            f"\n{rt}: n={r['start_cold']['n']} per case, measured {m.get('measured_at')}, "
            f"{m.get('cpu_model')}, {m.get('cpus')} CPUs / {m.get('memory_gib')} GiB visible "
            f"to Docker, {m.get('os')}, kernel {m.get('kernel')}, Docker {m.get('docker_version')}"
            + (f"; {r['host_note']}" if r.get("host_note") else "")
        )
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--iterations", type=int, default=30)
    ap.add_argument("--out", type=Path, default=Path("docs/benchmarks"))
    ap.add_argument("--host-note", default="", help="free text about the host (CPU model)")
    ap.add_argument("--report", type=Path, metavar="DIR", help="only print the table")
    args = ap.parse_args()
    if args.report:
        print(report(args.report))
        return 0
    if not ADMIN:
        print("SAFERUN_ADMIN_TOKEN is not set", file=sys.stderr)
        return 2

    b = Bench(args.iterations)
    results: dict[str, Any] = {"machine": machine_info(), "host_note": args.host_note}
    print(f"benchmarking {API} with {args.iterations} iterations per case ...", flush=True)

    e2e, warm_start, phases, fallbacks = b.case_warm()
    results["e2e_hello_warm"] = summary(e2e)
    results["e2e_hello_warm_server_phases_ms"] = phases
    results["start_warm"] = summary(warm_start)
    results["warm_cold_fallbacks"] = fallbacks
    print("warm done", flush=True)
    results["start_cold"] = summary(b.case_cold())
    print("cold done", flush=True)
    results["cpu_sieve"] = summary(b.case_exec(SIEVE, timeout_s=60))
    print("cpu done", flush=True)
    results["syscall_files"] = summary(b.case_exec(FILES, timeout_s=60))
    print("syscall done", flush=True)

    runtimes = sorted(b.runtime_seen)
    results["runtime"] = runtimes[0] if len(runtimes) == 1 else runtimes
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"results-{results['runtime']}.json"
    path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    print(f"\nruntime: {results['runtime']}  (written to {path})")
    print("| case | n | p50 ms | p95 ms | mean ms | min | max |")
    print("|---|---|---|---|---|---|---|")
    for case in ("e2e_hello_warm", "start_warm", "start_cold", "cpu_sieve", "syscall_files"):
        s = results[case]
        print(
            f"| {case} | {s['n']} | {s['p50']:.0f} | {s['p95']:.0f} | {s['mean']:.0f} "
            f"| {s['min']:.0f} | {s['max']:.0f} |"
        )
    print(f"(warm iterations that fell back to cold: {fallbacks})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
