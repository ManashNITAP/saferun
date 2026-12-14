# SafeRun

**Sandboxed code execution for AI agents.** Agents send Python over HTTP; SafeRun
runs it in a fresh container with no network, no secrets, no root, a read-only
system, and hard limits on CPU, memory, processes, disk, output and time, then
returns stdout, stderr, the exit code and any files the code wrote. A queue and
worker pool spread the load, a warm pool makes starts take milliseconds instead
of seconds, sessions keep state across calls, an opt-in proxy allows a short list
of domains, and an automated suite of 23 attacks checks the isolation on every
change. It also comes as an MCP server and a demo agent.

> Built as a learning project, step by step from [`SPEC.md`](SPEC.md). Every number
> below comes from a real run on the machine described in
> [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md); nothing is estimated.

## Architecture

```mermaid
flowchart LR
    C[Agent / MCP client] -->|HTTP + API key| A[API<br/>FastAPI, no Docker access]
    A --> P[(PostgreSQL)]
    A -->|run_id| R[(Redis Streams)]
    W[Workers] -->|consume| R
    W -->|Docker API| D[Docker: runc or gVisor]
    D --> S[Sandboxes<br/>warm pool, one-shot, sessions]
    S -.->|allowlist mode only| X[Squid proxy] -.-> I[(allowed domains)]
    W -->|live output| R
    A -->|WebSocket| C
```

The API never touches Docker; workers hold the Docker socket and never run user
code themselves. Details: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Quickstart

Needs Docker (Docker Desktop or Docker Engine) and a POSIX shell (Git Bash on Windows).

```bash
git clone https://github.com/ManashNITAP/saferun && cd saferun
./scripts/setup.sh                       # .env with a random admin token + sandbox image
docker compose up -d --build --wait      # API, 2 workers, Postgres, Redis, proxy
KEY=$(docker compose exec -T api saferun-cli create-key --name demo | awk '/^key:/ {print $2}')
curl -s localhost:8000/v1/runs -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"code": "print(6 * 7)", "wait": true}'
```

API docs: <http://localhost:8000/docs>. Monitoring:
`docker compose --profile observability up -d`, then <http://localhost:3000>.

## API examples

Run code with an input file and get a chart back:

```bash
curl -s localhost:8000/v1/runs -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{
  "code": "import pandas as pd, matplotlib.pyplot as plt\ndf = pd.read_csv(\"data.csv\")\ndf.plot()\nplt.savefig(\"/workspace/out/chart.png\")\nprint(df.sum())",
  "files": [{"path": "data.csv", "content_b64": "YSxiCjEsMgozLDQK"}],
  "timeout_s": 20, "wait": true}'
# -> {"run_id": "...", "status": "succeeded", "stdout": "...", "output_files": [{"path": "chart.png", ...}], ...}
curl -s -o chart.png localhost:8000/v1/runs/<run_id>/files/chart.png -H "Authorization: Bearer $KEY"
```

| Endpoint | What it does |
|---|---|
| `POST /v1/runs` | run code (`wait=true` for the result, otherwise 202 + `run_id`); `network="allowlist"`, `session_id`, limits, `Idempotency-Key` header |
| `GET /v1/runs/{id}` | status, stdout, stderr, exit code, timings, output files |
| `GET /v1/runs/{id}/files/{path}` | download an output file |
| `WS /v1/runs/{id}/stream` | live output (replays from the start) |
| `POST /v1/runs/{id}/cancel` | cancel a queued or running run |
| `POST /v1/sessions`, `GET`/`DELETE /v1/sessions/{id}` | long-lived sandbox for several runs |
| `GET /healthz`, `/readyz`, `/metrics` | operations |

From Python, MCP clients and agents: [`src/saferun/client.py`](src/saferun/client.py),
[`mcp_server/`](mcp_server/) and [`agent_demo/`](agent_demo/) (see
[`docs/DEMO.md`](docs/DEMO.md)).

## Results

Measured on a Windows 11 laptop (Ryzen 7 5800H, Docker Desktop on WSL2), runc,
2 workers, except the last two rows, which come from CI on a GitHub Ubuntu runner.
Method, raw data and caveats: [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md).

| What | Result |
|---|---|
| Sandbox start from the warm pool | 6 ms p50, 11 ms p95 |
| Sandbox start, cold (hardened `docker create` + `start`) | 4,204 ms p50, 4,868 ms p95 |
| `POST /v1/runs` with `wait=true`, hello world, warm, end to end | 631 ms p50, 1,282 ms p95 |
| Sustained throughput, saturated (Locust, 4 users) | 0.33 runs/s; container creation on Docker Desktop is the limit |
| Burst of 168 requests/s against a key limited to 60 runs/min | 99.8% answered 429 with `Retry-After`, p99 65 ms, no errors |
| Attack suite: 23 scenarios, 31 test cases | all pass on runc |
| Prompt-injection demo ([`docs/DEMO.md`](docs/DEMO.md)) | blocked: no secrets in the sandbox, no network |
| Leak check after 1,046 runs (integration, attack and chaos suites, then a 48-minute saturation soak) | 0 leaked containers, 0 leaked networks |
| Integration, attack and chaos suites on gVisor (`runsc`), CI | 87 passed, after fixing the ways gVisor differs from runc ([ADR 0037](docs/adr/0037-gvisor-runtime-differences.md)) |
| runc vs gVisor, same CI runner (p50) | 5,000 small files 458 ms vs 1,764 ms (about 3.9x); CPU-bound 157 vs 199 ms; cold start 93 vs 98 ms. Not measurable on the laptop: Docker Desktop cannot add runsc ([ADR 0033](docs/adr/0033-gvisor-not-on-docker-desktop.md)) |

![Grafana dashboard under load](docs/images/grafana-dashboard.png)

## Security model

Untrusted code runs as `nobody` with all capabilities dropped,
`no-new-privileges`, Docker's seccomp profile, a read-only root filesystem, small
tmpfs mounts, memory without swap, CPU and PID limits, file size limits, two
timeouts (inside the sandbox and a watchdog outside), output caps, and no network
by default. Sandboxes are used once and destroyed; the warm pool only creates them
early. Allowlist mode gives a run its own internal network shared only with a
Squid proxy that allows listed domains and refuses private and metadata
addresses; the host has no address on that network. Output files and tars from
the sandbox are treated as hostile (safe extraction, path checks, size caps,
downloads never rendered as HTML).

Each control is checked by an attack test in [`tests/attacks/`](tests/attacks/)
(fork bomb, memory bomb, output flood, disk fill, reading host secrets, the Docker
socket, cloud metadata, proxy bypass, private ranges, privilege escalation, a
malicious output tar, path traversal, cross-run leaks, orphan processes, session
races, and more). Full analysis: [`docs/THREAT_MODEL.md`](docs/THREAT_MODEL.md).

## Known limitations

- Under `runc`, sandboxes share the host kernel; a kernel exploit could escape.
  gVisor (`runsc`) closes most of that gap and the full test suite passes on it in
  CI, but it could not be installed on the Docker Desktop machine this was built on
  ([ADR 0033](docs/adr/0033-gvisor-not-on-docker-desktop.md)). Under gVisor an
  out-of-memory or fork-bomb run stops the whole sandbox, which also ends a session
  ([ADR 0037](docs/adr/0037-gvisor-runtime-differences.md)).
- Workers hold the Docker socket, which is root-equivalent on the host.
- Single host; no TLS in compose (put a reverse proxy in front); `/metrics` has no
  auth. Do not expose SafeRun to the internet as is.
- Allowlisted domains can receive data from code in allowlist mode.
- Python only.

## Future work

Firecracker microVMs, rootless Docker for workers, snapshot-based starts, S3/MinIO
for output files, Kubernetes, OpenTelemetry traces, more languages.

## Documentation

| | |
|---|---|
| [`docs/SETUP.md`](docs/SETUP.md) | install per OS, gVisor steps |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | components, request lifecycle, queue semantics |
| [`docs/THREAT_MODEL.md`](docs/THREAT_MODEL.md) | assets, attackers, controls, accepted risks |
| [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) | methods, machine, raw results |
| [`docs/DEMO.md`](docs/DEMO.md) | agent demo, prompt injection, MCP setup |
| [`docs/adr/`](docs/adr/README.md) | one record per design decision |
| [`docs/LEARNING_NOTES.md`](docs/LEARNING_NOTES.md) | the concepts behind each phase, with interview questions |

## License

MIT
