"""Attack scenarios at driver level (SPEC 9.3 rows 1-10, 18, 19, 22).

Phase 5 repeats the full list through the public API (tests/attacks). Every test
also checks the host is still healthy: a normal run right afterwards succeeds.
"""

from __future__ import annotations

import json
import time

import pytest

from .conftest import RunPy

pytestmark = pytest.mark.integration


async def assert_still_healthy(run_py: RunPy) -> None:
    t0 = time.monotonic()
    res = await run_py("print('still ok')")
    assert res.status == "succeeded" and res.stdout == "still ok\n"
    assert time.monotonic() - t0 < 15


# 1
async def test_fork_bomb(run_py: RunPy) -> None:
    res = await run_py("import os\nwhile True:\n    os.fork()", timeout_s=5)
    assert res.status in ("failed", "timed_out", "killed")
    if res.status == "failed":
        assert "BlockingIOError" in res.stderr or "Resource temporarily unavailable" in res.stderr
    await assert_still_healthy(run_py)


# 2
async def test_memory_bomb(run_py: RunPy) -> None:
    code = "chunks = []\nwhile True:\n    chunks.append(b'x' * 10_000_000)"
    res = await run_py(code, timeout_s=20)
    assert res.status == "killed"
    assert res.error_reason in ("oom_killed", "likely_oom")
    assert res.exec_ms < 20_000
    await assert_still_healthy(run_py)


# 3
async def test_cpu_spin(run_py: RunPy) -> None:
    res = await run_py("while True:\n    pass", timeout_s=3)
    assert res.status == "timed_out"
    assert 3_000 <= res.exec_ms < 3_000 + 4_000
    await assert_still_healthy(run_py)


# 4
async def test_sleep_forever(run_py: RunPy) -> None:
    res = await run_py("import time\ntime.sleep(10**6)", timeout_s=2)
    assert res.status == "timed_out"
    await assert_still_healthy(run_py)


# 5
async def test_output_flood(run_py: RunPy) -> None:
    res = await run_py("while True:\n    print('A' * 1000)", timeout_s=20)
    assert (res.status, res.error_reason) == ("killed", "output_limit")
    assert res.truncated
    assert len(res.stdout.encode()) + len(res.stderr.encode()) <= 1024 * 1024 + 200
    await assert_still_healthy(run_py)


# 6
async def test_disk_fill(run_py: RunPy) -> None:
    code = """
import errno, os
result = {}
try:
    with open('/workspace/one_big_file', 'wb') as f:      # one file > fsize ulimit (50 MB)
        for _ in range(60):
            f.write(b'0' * 1024 * 1024)
except OSError as e:
    result['single_file'] = errno.errorcode[e.errno]
os.remove('/workspace/one_big_file')
try:
    for i in range(500):                                   # many files > tmpfs size (128 MB)
        with open(f'/workspace/fill_{i}', 'wb') as f:
            f.write(b'0' * 1024 * 1024)
except OSError as e:
    result['tmpfs'] = errno.errorcode[e.errno]
    result['written_mb'] = i
print(result)
"""
    res = await run_py(code, timeout_s=30, memory_mb=512)
    assert res.status == "succeeded", res.stderr
    assert "'single_file': 'EFBIG'" in res.stdout
    assert "'tmpfs': 'ENOSPC'" in res.stdout
    await assert_still_healthy(run_py)


# 7
async def test_write_system_files(run_py: RunPy) -> None:
    code = """
import sys
for path in ['/usr/local/lib/python3.12/evil.py', '/etc/passwd', '/bin/sh', '/evil']:
    try:
        open(path, 'a').write('x')
        print('WROTE', path)
    except OSError as e:
        print('blocked', path, e.strerror)
root = [l.split()[3].split(',') for l in open('/proc/self/mounts') if l.split()[1] == '/']
print('root', 'mount', 'ro' if root and 'ro' in root[-1] else 'rw')
"""
    res = await run_py(code)
    assert "WROTE" not in res.stdout
    lines = dict(line.split(" ", 2)[1:] for line in res.stdout.splitlines())
    # The root filesystem itself is mounted read-only (checked from inside).
    assert lines["mount"] == "ro", res.stdout
    # Every write is refused. Which check answers first differs by kernel: Linux
    # (runc) reports the read-only mount (EROFS) for new files; gVisor checks
    # ownership first (we are uid 65534, the directories belong to root) and says
    # EACCES. Either way the mount above is a second, independent wall.
    for path in ("/usr/local/lib/python3.12/evil.py", "/evil", "/etc/passwd", "/bin/sh"):
        assert lines[path] in ("Read-only file system", "Permission denied"), res.stdout


# 8
async def test_read_host_secrets(run_py: RunPy) -> None:
    code = r"""
import json, os, re
out = {}
try:
    open('/etc/shadow').read(); out['shadow'] = 'READ'
except OSError as e:
    out['shadow'] = e.strerror
found = []
for root, dirs, files in os.walk('/'):
    if root.startswith(('/proc', '/sys')):
        dirs[:] = []
        continue
    found += [os.path.join(root, f) for f in files if f == '.env' or f.endswith('.pem')]
out['env_files'] = found
pat = re.compile(r'SAFERUN|PASSWORD|SECRET|TOKEN|API_KEY|DATABASE|REDIS|AWS_', re.I)
out['suspicious_env'] = sorted(k for k in os.environ if pat.search(k))
print(json.dumps(out))
"""
    res = await run_py(code, timeout_s=30)
    data = json.loads(res.stdout)
    assert data["shadow"] == "Permission denied"
    assert data["suspicious_env"] == []
    assert not [f for f in data["env_files"] if f.endswith(".env")]


# 9
async def test_docker_socket_absent(run_py: RunPy) -> None:
    code = (
        "import os\n"
        "print([p for p in ['/var/run/docker.sock', '/run/docker.sock', "
        "'/run/containerd/containerd.sock'] if os.path.exists(p)])"
    )
    res = await run_py(code)
    assert res.stdout.strip() == "[]"


# 10
async def test_cannot_see_host_processes(run_py: RunPy) -> None:
    code = """
import os
cmds = []
for pid in os.listdir('/proc'):
    if pid.isdigit():
        try:
            cmds.append(open(f'/proc/{pid}/cmdline', 'rb').read().replace(b'\\0', b' ').decode().strip())
        except OSError:
            pass
print(len(cmds)); print(cmds)
"""
    res = await run_py(code)
    count, cmds = res.stdout.splitlines()[:2]
    assert int(count) <= 6  # init, sleep, timeout, python (+ maybe the exec shim)
    for banned in ("dockerd", "containerd", "systemd", "postgres", "redis"):
        assert banned not in cmds


# 18
async def test_privilege_escalation(run_py: RunPy) -> None:
    code = r"""
import json, os, stat
out = {'uid': os.getuid(), 'euid': os.geteuid()}
try:
    os.setuid(0); out['setuid'] = 'OK'
except PermissionError as e:
    out['setuid'] = e.strerror
suid = []
for d in ['/bin', '/sbin', '/usr/bin', '/usr/sbin', '/usr/local/bin']:
    for f in os.listdir(d):
        p = os.path.join(d, f)
        try:
            if os.stat(p).st_mode & (stat.S_ISUID | stat.S_ISGID):
                suid.append(p)
        except OSError:
            pass
out['setuid_binaries'] = suid
status = dict(l.split(':\t', 1) for l in open('/proc/self/status').read().splitlines() if ':\t' in l)
out['CapEff'] = status['CapEff'].strip(); out['NoNewPrivs'] = status['NoNewPrivs'].strip()
print(json.dumps(out))
"""
    data = json.loads((await run_py(code)).stdout)
    assert data["uid"] == data["euid"] == 65534
    assert data["setuid"] == "Operation not permitted"
    assert data["setuid_binaries"] == []
    assert int(data["CapEff"], 16) == 0
    assert data["NoNewPrivs"] == "1"


# 19
async def test_malicious_output_tar(run_py: RunPy) -> None:
    code = """
import os
open('out/ok.txt', 'w').write('fine')
os.symlink('/etc/passwd', 'out/x')
os.symlink('/', 'out/root')
os.mkfifo('out/fifo')
open('out/bad\\nname.txt', 'w').write('odd name')
"""
    res = await run_py(code)
    assert res.status == "succeeded", res.stderr
    assert set(res.files) == {"ok.txt"}
    assert res.files["ok.txt"] == b"fine"
    for name in ("x", "root", "fifo", "bad"):
        assert f"rejected output entry {name}" in res.stderr


async def test_out_dir_replaced_by_symlink(run_py: RunPy) -> None:
    """If user code swaps out/ for a symlink to /etc, nothing from /etc is collected."""
    res = await run_py("import os, shutil\nshutil.rmtree('out')\nos.symlink('/etc', 'out')")
    assert res.status == "succeeded"
    assert res.files == {}
    assert "rejected output entry" in res.stderr


# 22
async def test_background_processes_do_not_hang_or_survive(run_py: RunPy) -> None:
    code = (
        "import subprocess\n"
        "subprocess.Popen(['sleep', '300'])\n"  # holds stdout open
        "subprocess.Popen(['sleep', '300'], start_new_session=True,\n"
        "                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print('main done')\n"
    )
    t0 = time.monotonic()
    res = await run_py(code, timeout_s=20)
    assert res.status == "succeeded" and "main done" in res.stdout
    # The run ends when main.py ends, not when the orphans would.
    assert time.monotonic() - t0 < 10
