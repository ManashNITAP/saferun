"""Database engine and session factory (SQLAlchemy async + asyncpg)."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def make_engine(database_url: str, pool_size: int = 10) -> AsyncEngine:
    """Create an async engine. ``pool_pre_ping`` drops dead connections after a DB restart."""
    return create_async_engine(
        database_url, pool_size=pool_size, max_overflow=10, pool_pre_ping=True
    )


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory. ``expire_on_commit=False`` keeps loaded rows usable after commit."""
    return async_sessionmaker(engine, expire_on_commit=False)
