import errno, os
for p in ["/usr/local/lib/python3.12/evil.py", "/etc/evil", "/evil"]:
    try:
        open(p, "w").write("x")
        print("WROTE", p)
    except OSError as e:
        print("DENIED", p, errno.errorcode.get(e.errno), e.strerror)
print("--- mounts")
for line in open("/proc/self/mounts"):
    print(line.rstrip())
for f in ["/sys/fs/cgroup/memory.events", "/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/pids.max", "/proc/self/cgroup"]:
    try:
        print("---", f, repr(open(f).read()[:300]))
    except OSError as e:
        print("---", f, "ERR", e)
print("--- mountinfo head")
print("".join(list(open("/proc/self/mountinfo"))[:8]))
