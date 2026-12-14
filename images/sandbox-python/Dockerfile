# SafeRun sandbox image: the environment untrusted code runs in.
#
# Kept deliberately small: Python + a few pinned data libraries. No compilers,
# no sudo, no SSH, no secrets. The container is started read-only with tmpfs
# mounts for /workspace and /tmp (see src/saferun/sandbox/docker_runtime.py).
FROM python:3.12-slim

# Pinned so every sandbox is identical and builds are reproducible.
RUN pip install --no-cache-dir \
        numpy==2.2.6 \
        pandas==2.2.3 \
        matplotlib==3.10.3 \
    # Strip setuid/setgid bits from every binary (su, mount, passwd, ...).
    # no-new-privileges already blocks them; this is defense in depth.
    && find / -xdev -perm /6000 -type f -exec chmod a-s {} + \
    # Mount points for the tmpfs areas. They are empty in the image.
    && mkdir -p /workspace \
    # Sanity check: the tools the worker relies on must exist.
    && command -v tar && command -v timeout && command -v base64 && command -v head

# Note: we measured whether pre-building matplotlib's font cache helps. It did not
# (first import ~0.6 s either way), so the runtime simply uses MPLCONFIGDIR=/tmp/mpl.

# The runtime always overrides user and command; these are safe defaults anyway.
USER 65534:65534
WORKDIR /workspace
CMD ["sleep", "infinity"]
