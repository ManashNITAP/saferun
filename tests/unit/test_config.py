"""Settings parsing: env vars with the SAFERUN_ prefix override defaults."""

import pytest

from saferun.config import Settings


def test_defaults_match_spec() -> None:
    s = Settings(_env_file=None)
    assert s.runtime == "runc"
    assert s.worker_concurrency == 4
    assert s.pool_target_size == 4
    assert s.egress_allowlist_domains == ["pypi.org", "files.pythonhosted.org"]
    assert s.proxy_url == "http://saferun-proxy:3128"


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAFERUN_RUNTIME", "runsc")
    monkeypatch.setenv("SAFERUN_EGRESS_ALLOWLIST", " a.org , ,b.org ")
    s = Settings(_env_file=None)
    assert s.runtime == "runsc"
    assert s.egress_allowlist_domains == ["a.org", "b.org"]


def test_invalid_runtime_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAFERUN_RUNTIME", "kata")
    with pytest.raises(ValueError):
        Settings(_env_file=None)
