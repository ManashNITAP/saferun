"""Tar building (inputs) and safe reading of untrusted output archives (ADR 0022)."""

from __future__ import annotations

import io
import tarfile

import pytest

from saferun.sandbox.files import UnsafePathError, build_input_tar, read_output_tar


def _tar(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for info, content in entries:
            tf.addfile(info, io.BytesIO(content) if content is not None else None)
    return buf.getvalue()


def _file(name: str, content: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(content)
    return info, content


def _special(name: str, kind: bytes, linkname: str = "") -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info, None


# ----------------------------------------------------------------- building
def test_build_input_tar_contains_files_parents_and_out() -> None:
    data = build_input_tar({"main.py": b"print(1)", "data/raw/x.csv": b"a,b\n"})
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        names = tf.getnames()
        assert {"out", "data", "data/raw", "main.py", "data/raw/x.csv"} <= set(names)
        # parents come before children so tar -x can create them in order
        assert names.index("data") < names.index("data/raw") < names.index("data/raw/x.csv")
        member = tf.getmember("main.py")
        assert (member.uid, member.gid, member.mode) == (65534, 65534, 0o644)
        f = tf.extractfile("main.py")
        assert f is not None and f.read() == b"print(1)"


def test_build_input_tar_rejects_bad_paths() -> None:
    with pytest.raises(UnsafePathError):
        build_input_tar({"../../etc/x": b"x"})


# ------------------------------------------------------------------ reading
def test_reads_regular_files() -> None:
    data = _tar([_file("out/a.txt", b"hello"), _file("out/sub/b.bin", b"\x00\x01")])
    res = read_output_tar(data, max_total_bytes=1000, max_files=10)
    assert res.files == {"out/a.txt": b"hello", "out/sub/b.bin": b"\x00\x01"}
    assert res.rejected == [] and not res.over_limit


def test_strips_dot_slash_prefix() -> None:
    res = read_output_tar(_tar([_file("./x.txt", b"1")]), 100, 10)
    assert res.files == {"x.txt": b"1"}


@pytest.mark.parametrize(
    "entry",
    [
        _file("../../evil", b"pwned"),  # traversal
        _file("/etc/evil", b"pwned"),  # absolute
        _special("out/x", tarfile.SYMTYPE, "/etc/passwd"),  # absolute symlink
        _special("out/y", tarfile.SYMTYPE, "../../../etc"),  # escaping symlink
        _special("out/z", tarfile.SYMTYPE, "a.txt"),  # even an inner symlink
        _special("out/h", tarfile.LNKTYPE, "out/a.txt"),  # hard link
        _special("out/dev", tarfile.CHRTYPE),  # device file
        _special("out/fifo", tarfile.FIFOTYPE),  # named pipe
        _file("out/back\\slash", b"x"),  # odd name
        _file("out/new\nline", b"x"),
    ],
)
def test_rejects_malicious_entries(entry: tuple[tarfile.TarInfo, bytes | None]) -> None:
    data = _tar([_file("out/a.txt", b"ok"), entry])
    res = read_output_tar(data, max_total_bytes=1000, max_files=10)
    assert res.files == {"out/a.txt": b"ok"}
    assert len(res.rejected) == 1


def test_enforces_file_count_cap() -> None:
    data = _tar([_file(f"f{i}.txt", b"x") for i in range(5)])
    res = read_output_tar(data, max_total_bytes=1000, max_files=3)
    assert len(res.files) == 3 and res.over_limit


def test_enforces_total_size_cap() -> None:
    data = _tar([_file("a", b"x" * 600), _file("b", b"y" * 600)])
    res = read_output_tar(data, max_total_bytes=1000, max_files=10)
    assert res.files == {"a": b"x" * 600} and res.over_limit


def test_garbage_archive_is_reported_not_raised() -> None:
    res = read_output_tar(b"this is not a tar archive" * 50, 1000, 10)
    assert res.files == {}
    assert res.rejected and "unreadable" in res.rejected[0]


def test_truncated_archive_is_reported_not_raised() -> None:
    data = _tar([_file("big", b"z" * 5000)])[:1024]
    res = read_output_tar(data, 10_000, 10)
    assert "big" not in res.files
