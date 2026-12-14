# Setting up a machine for SafeRun

SafeRun needs a **Linux Docker Engine** with cgroup v2. Its worker and test runner
run inside Linux containers, so the same commands work on Linux, macOS and Windows.

| Host | What to install | runc | gVisor (runsc) |
|---|---|---|---|
| Linux (Ubuntu 22.04+) | Docker Engine | yes | yes (install below) |
| Windows 10/11 | Docker Desktop (WSL2 backend) **or** Docker Engine inside an Ubuntu WSL2 distro | yes | only with Docker Engine inside Ubuntu WSL2 |
| macOS | Docker Desktop | yes | no (use a Linux VM) |

## 1. Common steps

```bash
# uv: Python package/env manager (https://docs.astral.sh/uv/)
curl -LsSf https://astral.sh/uv/install.sh | sh          # Linux/macOS
# Windows (PowerShell): py -3.12 -m pip install --user uv   then use `py -3.12 -m uv`

uv sync                                                   # create .venv with dev tools
docker build -t saferun/sandbox-python:latest images/sandbox-python
uv run python scripts/check_env.py                        # tells you what is missing
```

## 2. Windows with Docker Desktop (what this project was built on)

Docker Desktop runs a small Linux VM through WSL2. Containers, namespaces, cgroups,
tmpfs, seccomp and internal networks all work there, so **everything except gVisor
works**. Docker Desktop does not let you add the `runsc` runtime in a supported way,
because its VM is managed and the runtime binary would have to live inside it.

One Windows-specific detail: the Python Docker SDK talks to Docker Desktop over a
Windows *named pipe*, and named pipes cannot "half-close" (finish sending but keep
reading). File upload into sandboxes uses half-close (ADR 0012). The worker
therefore runs in a Linux container, where the Docker socket is a normal Unix
socket. The CLI falls back to a slower chunked upload when it detects a named pipe.

## 3. Optional: Ubuntu in WSL2 + Docker Engine + gVisor (needed for Phase 6 on Windows)

These commands need administrator rights / `sudo`. Run them yourself; each line
says what it does.

```powershell
# PowerShell as Administrator: install an Ubuntu distro under WSL2
wsl --install -d Ubuntu-24.04
```

Inside Ubuntu:

```bash
# Enable systemd so the Docker daemon can run as a service
printf '[boot]\nsystemd=true\n' | sudo tee /etc/wsl.conf
# (then in PowerShell: wsl --shutdown, and reopen Ubuntu)

# Install Docker Engine from Docker's apt repository
sudo apt-get update && sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
  https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list
sudo apt-get update && sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
sudo usermod -aG docker $USER        # use docker without sudo (log out and back in)

# Install gVisor from its apt repository (https://gvisor.dev/docs/user_guide/install/)
curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] \
  https://storage.googleapis.com/gvisor/releases release main" | sudo tee /etc/apt/sources.list.d/gvisor.list
sudo apt-get update && sudo apt-get install -y runsc
sudo runsc install                    # adds "runsc" to /etc/docker/daemon.json
sudo systemctl restart docker

# Verify
docker run --rm --runtime=runsc hello-world
```

Stop Docker Desktop first (or disable its WSL integration for this distro) so the
two engines do not fight over the `docker` command. Then clone the repo inside
Ubuntu and follow the README quickstart with `SAFERUN_RUNTIME=runsc` in `.env`.

## 4. Linux cloud VM fallback

If gVisor does not work under WSL2 on your machine, a small Ubuntu VM (2 vCPU,
4 GB RAM) works. Use the "Install Docker Engine" and "Install gVisor" blocks above.
The GitHub Actions workflow in `.github/workflows/ci.yml` also runs the integration,
attack and chaos suites on gVisor on GitHub's Ubuntu runners, then benchmarks runsc
against runc on the same runner. gVisor behaves differently from runc in a few
visible ways (no DNS inside the sandbox, an out-of-memory run stops the whole
sandbox); see ADR 0037.

## 5. Requirements worth knowing

- **Docker Engine features used by allowlist mode** (ADR 0035): `internal` bridge
  networks created with the option `com.docker.network.bridge.inhibit_ipv4=true`,
  so the host has no address on a sandbox's network. Verified on Docker Desktop
  29.9 (Engine API 1.56). Recent Docker Engine releases on Linux support it too;
  the attack suite (row 16) fails loudly if a sandbox can reach the host.
- **No external DNS on internal networks.** Docker's embedded DNS does not forward
  queries from internal networks, so an allowlist sandbox cannot resolve (or leak
  data through) external names. Attack 15 checks this on your engine.
- **Docker socket group on Linux.** The worker runs as uid 10001 and gets the
  socket's group. On Docker Desktop that is 0 (the default). On Linux set
  `DOCKER_SOCKET_GID` in `.env` to the output of `stat -c %g /var/run/docker.sock`.
- **One SafeRun stack per Docker host.** The egress proxy has the fixed container
  name `saferun-proxy` (workers and sandboxes find it by that name).
- **Internet access** is needed to build images and for the allowlist attack tests
  (row 14 installs `six` from PyPI through the proxy).
