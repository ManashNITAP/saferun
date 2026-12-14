#!/usr/bin/env sh
# One-time setup for a fresh clone: create .env and build the sandbox image.
#   ./scripts/setup.sh
# Safe to run again: it never overwrites an existing admin token.
set -eu
cd "$(dirname "$0")/.."

command -v docker >/dev/null 2>&1 || { echo "Docker is not installed (docs/SETUP.md)"; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker is not running"; exit 1; }

[ -f .env ] || cp .env.example .env

# A random admin token instead of the placeholder (the admin API is off with it).
if grep -q '^SAFERUN_ADMIN_TOKEN=change-me$' .env; then
  token=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
  sed -i.bak "s/^SAFERUN_ADMIN_TOKEN=change-me$/SAFERUN_ADMIN_TOKEN=$token/" .env
  echo "Generated SAFERUN_ADMIN_TOKEN in .env"
fi
if grep -q '^GRAFANA_ADMIN_PASSWORD=change-me$' .env; then
  pw=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
  sed -i.bak "s/^GRAFANA_ADMIN_PASSWORD=change-me$/GRAFANA_ADMIN_PASSWORD=$pw/" .env
fi

# The worker joins the group that owns the Docker socket *as containers see it*
# (0 on Docker Desktop, the "docker" group on Linux). Ask a throwaway container.
gid=$(MSYS_NO_PATHCONV=1 docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
  alpine:3.21 stat -c %g /var/run/docker.sock)
sed -i.bak "s/^DOCKER_SOCKET_GID=.*/DOCKER_SOCKET_GID=$gid/" .env
echo "DOCKER_SOCKET_GID=$gid"
rm -f .env.bak

echo "Building the sandbox image (python:3.12-slim + numpy, pandas, matplotlib)..."
docker build -q -t saferun/sandbox-python:latest images/sandbox-python
echo "Done. Next: docker compose up -d --build --wait"
