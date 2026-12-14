"""Path validation is the single gate for every file name we accept."""

import pytest

from saferun.sandbox.files import UnsafePathError, validate_relative_path


@pytest.mark.parametrize(
    "path", ["data.csv", "a/b.csv", "dir/sub/file.tar.gz", "Ünïcode.txt", "a b.txt"]
)
def test_accepts_safe_relative_paths(path: str) -> None:
    assert validate_relative_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",  # empty
        "/etc/passwd",  # absolute
        "../x",  # escape
        "a/../../x",  # escape in the middle
        "./a",  # '.' segment
        "a//b",  # empty segment
        "a/",  # trailing slash
        "a\\b",  # backslash (Windows-style traversal)
        "..\\..\\x",
        "a\x00b",  # NUL
        "a\nb",  # newline
        "x" * 300,  # too long
        "a/" + "y" * 150,  # segment too long
    ],
)
def test_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises(UnsafePathError):
        validate_relative_path(path)
