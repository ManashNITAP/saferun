"""File handling between the worker and sandboxes (SPEC 8.7, ADR 0012, ADR 0022).

* ``validate_relative_path``: the one place that decides whether a file name
  from a user (input) or from a sandbox (output) is acceptable.
* ``build_input_tar``: packs ``main.py`` and input files into a tar archive that
  is streamed into the sandbox and unpacked there by ``tar -x``.
* ``read_output_tar``: reads the tar that the sandbox produced from
  ``/workspace/out``. That archive is *untrusted*: the code that ran may have
  planted symlinks, devices or odd names. We never write it to the worker's disk
  with names taken from the archive; we read regular files into memory after
  running Python's ``data`` extraction filter and our own path checks.
"""

from __future__ import annotations

import io
import tarfile
import time
import unicodedata

from saferun.limits import PATH_MAX_CHARS, PATH_SEGMENT_MAX_CHARS
from saferun.sandbox.runtime import CollectedFiles

SANDBOX_UID = 65534
SANDBOX_GID = 65534
# Python's data filter needs a destination path to reason about. We never extract
# there; any path that does not exist on the worker works.
_FILTER_DEST = "/nonexistent-saferun-dest"


class UnsafePathError(ValueError):
    """A file path that could escape its folder or confuse tools."""


def validate_relative_path(path: str) -> str:
    """Return ``path`` unchanged if it is a safe relative path, else raise.

    Accepted: ``data.csv``, ``a/b.csv``. Rejected: absolute paths, ``..`` or
    ``.`` segments, empty segments (``a//b``, trailing ``/``), backslashes, NUL and
    other control characters, and over-long names.
    """
    if not path:
        raise UnsafePathError("path is empty")
    if len(path) > PATH_MAX_CHARS:
        raise UnsafePathError(f"path is longer than {PATH_MAX_CHARS} characters")
    if "\\" in path:
        raise UnsafePathError("backslashes are not allowed; use '/'")
    # Control characters (NUL, newline, ...) break tools and logs.
    if any(unicodedata.category(ch) == "Cc" for ch in path):
        raise UnsafePathError("control characters are not allowed")
    if path.startswith("/"):
        raise UnsafePathError("absolute paths are not allowed")
    for segment in path.split("/"):
        if segment == "":
            raise UnsafePathError("empty path segment ('//' or trailing '/')")
        if segment in (".", ".."):
            raise UnsafePathError("'.' and '..' segments are not allowed")
        if len(segment) > PATH_SEGMENT_MAX_CHARS:
            raise UnsafePathError(f"a path segment is longer than {PATH_SEGMENT_MAX_CHARS}")
    return path


def _add_dir(tf: tarfile.TarFile, name: str, mtime: float) -> None:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    info.uid, info.gid, info.mtime = SANDBOX_UID, SANDBOX_GID, mtime
    tf.addfile(info)


def _add_file(tf: tarfile.TarFile, name: str, content: bytes, mtime: float) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(content)
    info.mode = 0o644
    info.uid, info.gid, info.mtime = SANDBOX_UID, SANDBOX_GID, mtime
    tf.addfile(info, io.BytesIO(content))


def build_input_tar(files: dict[str, bytes]) -> bytes:
    """Build the tar archive that is unpacked into ``/workspace``.

    Contains every given file (the worker passes the code as ``main.py``), the
    parent folders those files need, and an empty ``out/`` folder for results.
    """
    mtime = time.time()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        dirs: set[str] = {"out"}
        for path in files:
            validate_relative_path(path)
            parts = path.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                dirs.add("/".join(parts[:i]))
        # Parents before children so tar creates them in order.
        for d in sorted(dirs, key=lambda p: (p.count("/"), p)):
            _add_dir(tf, d, mtime)
        for path, content in files.items():
            _add_file(tf, path, content, mtime)
    return buf.getvalue()


def read_output_tar(data: bytes, max_total_bytes: int, max_files: int) -> CollectedFiles:
    """Safely read regular files out of an untrusted tar archive.

    ``data`` must already be capped by the caller (we never read an unbounded
    stream). Entries are refused, with a reason in ``rejected``, when they are not
    regular files (symlinks, hard links, devices, FIFOs), fail Python's ``data``
    filter (absolute paths, ``..`` escapes), or fail ``validate_relative_path``.
    """
    result = CollectedFiles()
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tf:
            for member in tf:
                name = member.name
                while name.startswith("./"):
                    name = name[2:]
                if name in ("", ".") or member.isdir():
                    continue
                shown = name.encode("unicode_escape").decode("ascii")[:120]
                try:
                    tarfile.data_filter(member, _FILTER_DEST)
                except tarfile.FilterError as exc:
                    result.rejected.append(f"{shown}: {type(exc).__name__}")
                    continue
                if not member.isreg():
                    result.rejected.append(f"{shown}: not a regular file")
                    continue
                try:
                    validate_relative_path(name)
                except UnsafePathError as exc:
                    result.rejected.append(f"{shown}: {exc}")
                    continue
                if len(result.files) >= max_files or total + member.size > max_total_bytes:
                    result.over_limit = True
                    break
                fileobj = tf.extractfile(member)
                if fileobj is None:  # pragma: no cover - isreg() guarantees a file
                    continue
                content = fileobj.read(member.size)
                result.files[name] = content
                total += len(content)
    except (tarfile.TarError, EOFError) as exc:
        result.rejected.append(f"archive unreadable: {type(exc).__name__}")
    return result
