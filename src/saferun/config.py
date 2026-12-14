"""Central configuration, read from environment variables (prefix ``SAFERUN_``).

Every component (API, worker, CLI, tests) builds one ``Settings`` object. Keeping
all knobs in one typed class means a typo in an env var name is caught at start-up
instead of silently using a default.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

RuntimeName = Literal["runc", "runsc"]


class Settings(BaseSettings):
    """All SafeRun settings. Defaults match SPEC section 8.2."""

    model_config = SettingsConfigDict(env_prefix="SAFERUN_", env_file=".env", extra="ignore")

    # --- infrastructure -------------------------------------------------------
    database_url: str = "postgresql+asyncpg://saferun:saferun@postgres:5432/saferun"
    redis_url: str = "redis://redis:6379/0"

    # --- sandboxes ------------------------------------------------------------
    runtime: RuntimeName = "runc"
    sandbox_image: str = "saferun/sandbox-python:latest"
    worker_concurrency: int = Field(default=4, ge=1, le=64)
    pool_target_size: int = Field(default=4, ge=0, le=64)
    pool_max_idle_seconds: int = Field(default=600, ge=10)
    allowlist_max_concurrent: int = Field(default=4, ge=1, le=32)
    # Comma separated; written into the Squid allowlist by the proxy container.
    egress_allowlist: str = "pypi.org,files.pythonhosted.org"
    proxy_container: str = "saferun-proxy"
    proxy_port: int = 3128

    # --- storage / logs ---------------------------------------------------------
    blob_dir: str = "/data/blobs"
    run_log_ttl_seconds: int = Field(default=3600, ge=60)

    # --- security ---------------------------------------------------------------
    # Placeholder on purpose: the API refuses admin calls until a real token is set.
    admin_token: str = "change-me"  # noqa: S105
    auth_cache_ttl_seconds: float = 30.0
    max_body_bytes: int = 15 * 1024 * 1024

    # --- queue / recovery ----------------------------------------------------------
    # How long a job may sit un-acked before another worker considers reclaiming it.
    # A live owner (fresh heartbeat) is never interfered with, see queue recovery.
    recovery_min_idle_ms: int = Field(default=120_000, ge=1_000)
    recovery_interval_seconds: float = 30.0
    reaper_interval_seconds: float = 30.0

    # --- observability -------------------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = True
    worker_metrics_port: int = 9101

    @property
    def egress_allowlist_domains(self) -> list[str]:
        """The allowlist as a clean list of domain names."""
        return [d.strip() for d in self.egress_allowlist.split(",") if d.strip()]

    @property
    def proxy_url(self) -> str:
        """The proxy by name (for the stack itself). Sandboxes get its IP address on
        their run network instead (``sandbox/network.py``)."""
        return f"http://{self.proxy_container}:{self.proxy_port}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings (cached so env parsing happens once)."""
    return Settings()
