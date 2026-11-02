"""Two uvicorn workers create the schema at once: the loser of the race must not die."""
import sqlite3

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from lightfall_logbook import app as app_mod
from lightfall_logbook.models import Base


def _race(message: str):
    return OperationalError("CREATE TABLE content_items", {}, sqlite3.OperationalError(message))


@pytest.mark.parametrize("message", ["table content_items already exists",
                                     "duplicate column name: groups"])
async def test_create_schema_survives_the_other_worker_winning(tmp_path, monkeypatch, message):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
    real = Base.metadata.create_all
    calls = []

    def flaky(conn, *a, **kw):
        calls.append(1)
        if len(calls) == 1:
            real(conn, *a, **kw)  # the other worker got there first...
            raise _race(message)  # ...so this one sees "already exists"
        return real(conn, *a, **kw)

    monkeypatch.setattr(Base.metadata, "create_all", flaky)
    await app_mod.create_schema(engine)
    assert len(calls) == 2
    async with engine.connect() as conn:
        names = await conn.run_sync(lambda c: set(c.dialect.get_table_names(c)))
    assert "content_items" in names
    await engine.dispose()


async def test_create_schema_reraises_other_errors(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")

    def broken(conn, *a, **kw):
        raise _race("disk I/O error")

    monkeypatch.setattr(Base.metadata, "create_all", broken)
    with pytest.raises(OperationalError):
        await app_mod.create_schema(engine)
    await engine.dispose()
