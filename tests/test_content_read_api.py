"""Shared content: list, download and history for any signed-in caller."""
import hashlib

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.content_helpers import make_bundle, seed_revision
from tests.scoped_helpers import ALICE, MAINT, make_client

BR = "branch:7.0.1.1"
BASE = "/logbook/scopes"


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTENT_STORAGE_DIR", str(tmp_path / "bundles"))
    async with make_client(tmp_path, monkeypatch) as (tc, _pub):
        await tc.get("/health")
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scoped.db'}")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        yield tc, factory, tc.app.state.bundle_store
        await engine.dispose()


async def test_list_shows_current_items_only_with_etag(env):
    tc, factory, store = env
    await seed_revision(factory, store, BR, "plan", "xafs_scan", make_bundle({"a.py": b"1"}))
    await seed_revision(factory, store, BR, "skill", "gone", make_bundle({"SKILL.md": b"x"}),
                        current=False)
    r = await tc.get(f"{BASE}/{BR}/content", headers=ALICE)
    assert r.status_code == 200
    body = r.json()
    assert [(i["type"], i["name"]) for i in body["items"]] == [("plan", "xafs_scan")]
    assert body["items"][0]["revision"] == 1 and body["items"][0]["published_by"] == "seed"
    again = await tc.get(f"{BASE}/{BR}/content",
                         headers={**ALICE, "If-None-Match": r.headers["ETag"]})
    assert again.status_code == 304


async def test_any_signed_in_user_reads_but_not_anonymous(env, monkeypatch):
    tc, _, _ = env
    assert (await tc.get(f"{BASE}/{BR}/content", headers=ALICE)).status_code == 200
    # Dev mode stands in a dev-user for header-less requests; production does not.
    monkeypatch.setattr("lightfall_logbook.auth.dev_mode_enabled", lambda: False)
    assert (await tc.get(f"{BASE}/{BR}/content")).status_code == 401


@pytest.mark.parametrize("scope,status", [("beamline:9.9.9", 404), ("user:alice", 422)])
async def test_unknown_and_user_scopes(env, scope, status):
    tc, _, _ = env
    assert (await tc.get(f"{BASE}/{scope}/content", headers=ALICE)).status_code == status


async def test_unknown_type_is_422(env):
    tc, _, _ = env
    r = await tc.get(f"{BASE}/{BR}/content/macro/x/history", headers=ALICE)
    assert r.status_code == 422


async def test_download_current_and_older_revision(env):
    tc, factory, store = env
    v1 = make_bundle({"a.py": b"one"})
    v2 = make_bundle({"a.py": b"two"})
    r1 = await seed_revision(factory, store, BR, "plan", "p", v1)
    await seed_revision(factory, store, BR, "plan", "p", v2)
    other = await seed_revision(factory, store, BR, "plan", "q", make_bundle({"b.py": b"q"}))
    cur = await tc.get(f"{BASE}/{BR}/content/plan/p/bundle", headers=ALICE)
    assert cur.status_code == 200 and cur.content == v2
    assert cur.headers["X-Content-SHA256"] == hashlib.sha256(v2).hexdigest()
    old = await tc.get(f"{BASE}/{BR}/content/plan/p/bundle", params={"revision": r1},
                       headers=ALICE)
    assert old.status_code == 200 and old.content == v1
    wrong = await tc.get(f"{BASE}/{BR}/content/plan/p/bundle", params={"revision": other},
                         headers=ALICE)
    assert wrong.status_code == 404


async def test_retracted_item_has_no_current_bundle(env):
    tc, factory, store = env
    await seed_revision(factory, store, BR, "plan", "p", make_bundle({"a.py": b"1"}),
                        current=False)
    assert (await tc.get(f"{BASE}/{BR}/content/plan/p/bundle",
                         headers=ALICE)).status_code == 404


async def test_download_missing_file_is_404_listing_still_works(env):
    tc, factory, store = env
    data = make_bundle({"a.py": b"lost"})
    await seed_revision(factory, store, BR, "plan", "p", data)
    sha = hashlib.sha256(data).hexdigest()
    (store._root / sha[:2] / sha).unlink()
    r = await tc.get(f"{BASE}/{BR}/content/plan/p/bundle", headers=ALICE)
    assert r.status_code == 404 and "missing" in r.json()["detail"].lower()
    assert (await tc.get(f"{BASE}/{BR}/content", headers=ALICE)).status_code == 200


async def test_history_newest_first_with_current_flag(env):
    tc, factory, store = env
    r1 = await seed_revision(factory, store, BR, "agent", "helper",
                             make_bundle({"helper.md": b"1"}), message="first")
    r2 = await seed_revision(factory, store, BR, "agent", "helper",
                             make_bundle({"helper.md": b"2"}), message="second")
    hist = (await tc.get(f"{BASE}/{BR}/content/agent/helper/history", headers=MAINT)).json()
    assert [(h["revision"], h["current"], h["message"]) for h in hist] == [
        (r2, True, "second"), (r1, False, "first")]
    missing = await tc.get(f"{BASE}/{BR}/content/agent/nope/history", headers=ALICE)
    assert missing.status_code == 404


async def test_listing_and_history_include_declared_counts(env):
    tc, factory, store = env
    await seed_revision(factory, store, BR, "plugin", "xas_tools", make_bundle({"a.py": b"1"}),
                        manifest={"file_count": 3, "uncompressed_size": 1234})
    await seed_revision(factory, store, BR, "plan", "old", make_bundle({"b.py": b"2"}))
    items = {i["name"]: i for i in (await tc.get(f"{BASE}/{BR}/content", headers=ALICE)).json()["items"]}
    assert (items["xas_tools"]["file_count"], items["xas_tools"]["uncompressed_size"]) == (3, 1234)
    assert (items["old"]["file_count"], items["old"]["uncompressed_size"]) == (None, None)
    hist = (await tc.get(f"{BASE}/{BR}/content/plugin/xas_tools/history", headers=ALICE)).json()
    assert (hist[0]["file_count"], hist[0]["uncompressed_size"]) == (3, 1234)


async def test_download_streams_same_bytes_and_headers(env):
    tc, factory, store = env
    data = make_bundle({"big.bin": bytes(range(256)) * 4096})
    await seed_revision(factory, store, BR, "plan", "p", data)
    r = await tc.get(f"{BASE}/{BR}/content/plan/p/bundle", headers=ALICE)
    assert r.status_code == 200 and r.content == data
    assert r.headers["content-type"].startswith("application/zip")
    assert r.headers["X-Content-SHA256"] == hashlib.sha256(data).hexdigest()
    assert int(r.headers["content-length"]) == len(data)


async def test_listing_include_retracted(env):
    tc, factory, store = env
    await seed_revision(factory, store, BR, "plan", "live", make_bundle({"a.py": b"1"}))
    await seed_revision(factory, store, BR, "skill", "gone", make_bundle({"SKILL.md": b"x"}),
                        current=False)
    v2 = await seed_revision(factory, store, BR, "skill", "gone",
                             make_bundle({"SKILL.md": b"y"}), current=False)
    r = await tc.get(f"{BASE}/{BR}/content", params={"include_retracted": 1}, headers=ALICE)
    assert r.status_code == 200
    items = {i["name"]: i for i in r.json()["items"]}
    assert items["live"]["retracted"] is False
    gone = items["gone"]
    assert gone["retracted"] is True and gone["revision"] == v2
    for key in ("sha256", "size", "published_by", "published_at", "author", "file_count",
                "uncompressed_size"):
        assert key in gone
    again = await tc.get(f"{BASE}/{BR}/content", params={"include_retracted": 1},
                         headers={**ALICE, "If-None-Match": r.headers["ETag"]})
    assert again.status_code == 304


async def test_listing_marks_include_retracted(env):
    # Lets a client tell "nothing retracted here" from a server that ignores the flag.
    tc, factory, store = env
    full = await tc.get(f"{BASE}/{BR}/content", params={"include_retracted": 1},
                        headers=ALICE)
    assert full.status_code == 200
    assert full.json()["include_retracted"] is True and full.json()["items"] == []
    plain = await tc.get(f"{BASE}/{BR}/content", headers=ALICE)
    assert "include_retracted" not in plain.json()


async def test_plain_listing_unchanged_and_etag_differs(env):
    tc, factory, store = env
    await seed_revision(factory, store, BR, "plan", "live", make_bundle({"a.py": b"1"}))
    await seed_revision(factory, store, BR, "skill", "gone", make_bundle({"SKILL.md": b"x"}),
                        current=False)
    plain = await tc.get(f"{BASE}/{BR}/content", headers=ALICE)
    full = await tc.get(f"{BASE}/{BR}/content", params={"include_retracted": 1}, headers=ALICE)
    assert [i["name"] for i in plain.json()["items"]] == ["live"]
    assert all("retracted" not in i for i in plain.json()["items"])
    assert plain.headers["ETag"] != full.headers["ETag"]
    stale = await tc.get(f"{BASE}/{BR}/content", params={"include_retracted": 1},
                         headers={**ALICE, "If-None-Match": plain.headers["ETag"]})
    assert stale.status_code == 200


async def test_plain_listing_etag_is_the_pre_retracted_formula(env):
    import hashlib, json
    tc, factory, store = env
    await seed_revision(factory, store, BR, "plan", "live", make_bundle({"a.py": b"1"}))
    plain = await tc.get(f"{BASE}/{BR}/content", headers=ALICE)
    key = [(i["type"], i["name"], i["revision"], i["sha256"]) for i in plain.json()["items"]]
    old = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
    assert plain.headers["ETag"] == old and plain.json()["etag"] == old
