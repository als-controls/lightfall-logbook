"""Shared content API: plans, plugins, agents, skills and stories published to a scope.

Bundles are zips the client makes; the server stores and serves their bytes and never
opens them. Items point at their current immutable revision; retract clears the pointer.
Read: any signed-in caller, for any facility/beamline/branch scope in the tree.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from lightfall_settings import role_at_least, role_on
from litestar import Controller, Request, Response, get, post
from litestar.connection import ASGIConnection
from litestar.datastructures import UploadFile
from litestar.enums import RequestEncodingType
from litestar.exceptions import (
    HTTPException,
    NotFoundException,
    PermissionDeniedException,
)
from litestar.exceptions.http_exceptions import RequestEntityTooLarge
from litestar.handlers import BaseRouteHandler
from litestar.params import Body
from litestar.response import File
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from lightfall_logbook.bundle_store import BundleStore, BundleTooLarge
from lightfall_logbook.scoped_api import (
    _caller,
    _cfg,
    _chain,
    _is_agent,
    _parse_scope,
    _publish,
    _tree,
    _unprocessable,
)
from lightfall_logbook.scoped_config import ContentPolicy
from lightfall_logbook.scoped_models import ContentItemRow, ContentRevisionRow
from lightfall_logbook.scoped_store import _iso, add_audit

CONTENT_TYPES = frozenset({"plan", "plugin", "agent", "skill", "story"})
CONTENT_SUBJECT = "lightfall.content.changed"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SOURCE_MAX = 2048  # bytes of JSON


class Manifest(BaseModel):
    """What the client declares about a bundle; the server can't check what's inside it."""

    model_config = ConfigDict(extra="forbid")

    type: str
    name: str
    file_count: int = Field(ge=1)
    uncompressed_size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    message: str = Field(default="", max_length=1000)
    author: str | None = Field(default=None, max_length=256)
    agent: bool = False
    source: dict[str, str] = Field(default_factory=dict)

    @field_validator("source")
    @classmethod
    def _small_source(cls, value: dict[str, str]) -> dict[str, str]:
        if len(json.dumps(value)) > _SOURCE_MAX:
            raise ValueError(f"source is larger than {_SOURCE_MAX} bytes")
        return value


class RestoreBody(BaseModel):
    revision: int


def _too_large(detail: str) -> HTTPException:
    return HTTPException(status_code=413, detail=detail)


def _size_cap_text(hard_max: int) -> str:
    return f"The bundle is larger than this server accepts ({hard_max / 2**20:.3g} MB)."


def _conflict() -> HTTPException:
    return HTTPException(status_code=409, detail="changed concurrently; retry")


_CHUNK = 1024 * 1024


def _store(request: Request) -> BundleStore:
    return request.app.state.bundle_store


async def _target(request: Request, db_session: AsyncSession, scope_id: str):
    """``(scope, chain)`` for ``scope_id``: 404 if not in the tree, 422 for user scopes."""
    scope = _parse_scope(scope_id)
    if scope.kind == "user":
        raise _unprocessable("content can't be stored at user scope")
    return scope, _chain(await _tree(request, db_session), scope)  # 404 for unknown scopes


async def _maintainer_guard(connection: ASGIConnection, _handler: BaseRouteHandler) -> None:
    """Refuse a publish from a non-maintainer before Litestar reads the multipart body.

    Route guards run ahead of ``data`` resolution, so an operator's 400 MB upload gets a
    403 without the server spooling any of it. It opens its own session: the ``db_session``
    dependency is resolved together with the body, after the guards.
    """
    request = connection  # a Request for HTTP routes
    scope_id = connection.path_params["scope_id"]
    _check_item(connection.path_params["type_"], connection.path_params["name"])
    _, groups = _caller(request)
    async with request.app.state.session_factory() as session:
        target, chain = await _target(request, session, scope_id)
    role = role_on(target, chain, groups, _cfg(request).facility_grants)
    if not role_at_least(role, "maintainer"):
        raise PermissionDeniedException(f"maintainer role required on {target}")


def _check_policy(policy: ContentPolicy, size: int, manifest: Manifest) -> None:
    for value, limit, what in (
        (size, policy.max_bundle_bytes, "max_bundle_bytes"),
        (manifest.uncompressed_size, policy.max_uncompressed_bytes, "max_uncompressed_bytes"),
        (manifest.file_count, policy.max_files, "max_files"),
    ):
        if value > limit:
            raise _too_large(f"{what} is {limit}; this bundle has {value}")


def _check_item(type_: str, name: str) -> None:
    if type_ not in CONTENT_TYPES:
        raise _unprocessable(f"unknown content type {type_!r}")
    if not _NAME.match(name) or ".." in name:
        raise _unprocessable(f"invalid content name {name!r}")


def _check_if_match(request: Request, item: ContentItemRow) -> None:
    """Honour ``If-Match: <revision>|none`` against the item's current revision (412 if stale)."""
    header = request.headers.get("If-Match")
    if header is None:
        return
    text = header.strip().strip('"')
    if text.lower() == "none":
        expected = None
    else:
        try:
            expected = int(text)
        except ValueError:
            raise _unprocessable("If-Match must be a revision number or 'none'") from None
    if item.current_revision != expected:
        now = "none" if item.current_revision is None else item.current_revision
        raise HTTPException(status_code=412,
                            detail=f"changed since you looked: current revision is {now}")


def _revision_record(rev: ContentRevisionRow) -> dict[str, Any]:
    declared = rev.manifest or {}  # the publisher's word; clients enforce it when unpacking
    return {"revision": rev.id, "sha256": rev.sha256, "size": rev.size,
            "published_by": rev.published_by, "published_at": _iso(rev.published_at),
            "author": rev.author, "file_count": declared.get("file_count"),
            "uncompressed_size": declared.get("uncompressed_size")}


async def _item(db_session: AsyncSession, scope: str, type_: str,
                name: str) -> ContentItemRow:
    item = await db_session.get(ContentItemRow, (scope, type_, name))
    if item is None:
        raise NotFoundException(f"No {type_} {name!r} at {scope}")
    return item


class ContentController(Controller):
    path = "/logbook/scopes/{scope_id:str}/content"

    @get("/")
    async def list_content(self, scope_id: str, request: Request, db_session: AsyncSession,
                           include_retracted: int = 0) -> Response[Any]:
        """Current items; ``include_retracted=1`` adds retracted ones (last revision, flagged)."""
        _caller(request)  # signed in
        scope = str((await _target(request, db_session, scope_id))[0])
        if include_retracted:
            newest = (select(func.max(ContentRevisionRow.id))
                      .where(ContentRevisionRow.scope == ContentItemRow.scope,
                             ContentRevisionRow.type == ContentItemRow.type,
                             ContentRevisionRow.name == ContentItemRow.name)
                      .correlate(ContentItemRow).scalar_subquery())
            q = (select(ContentItemRow, ContentRevisionRow)
                 .join(ContentRevisionRow, ContentRevisionRow.id ==
                       func.coalesce(ContentItemRow.current_revision, newest)))
        else:
            q = (select(ContentItemRow, ContentRevisionRow)
                 .join(ContentRevisionRow,
                       ContentRevisionRow.id == ContentItemRow.current_revision))
        q = q.where(ContentItemRow.scope == scope).order_by(ContentItemRow.type,
                                                            ContentItemRow.name)
        items = []
        for item, rev in (await db_session.execute(q)).all():
            entry = {"type": item.type, "name": item.name, **_revision_record(rev)}
            if include_retracted:
                entry["retracted"] = item.current_revision is None
            items.append(entry)
        if include_retracted:
            key: list[Any] = [(i["type"], i["name"], i["revision"], i["sha256"],
                               i["retracted"]) for i in items]
            key.insert(0, "include_retracted")  # never equal to the plain listing's ETag
        else:  # keep the plain listing's ETag as it always was: no refetch at deploy
            key = [(i["type"], i["name"], i["revision"], i["sha256"]) for i in items]
        etag = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
        if request.headers.get("If-None-Match") == etag:
            return Response(content=b"", status_code=304, headers={"ETag": etag})
        body: dict[str, Any] = {"scope": scope, "items": items, "etag": etag}
        if include_retracted:
            # Tells a client this server honoured the flag, even when ``items`` is empty.
            body["include_retracted"] = True
        return Response(content=body, headers={"ETag": etag})

    @get("/{type_:str}/{name:str}/bundle")
    async def download(self, scope_id: str, type_: str, name: str, request: Request,
                       db_session: AsyncSession, revision: int | None = None) -> File:
        _caller(request)
        scope = str((await _target(request, db_session, scope_id))[0])
        _check_item(type_, name)
        item = await _item(db_session, scope, type_, name)
        rev_id = revision if revision is not None else item.current_revision
        if rev_id is None:
            raise NotFoundException(f"{type_} {name!r} at {scope} is retracted")
        rev = await db_session.get(ContentRevisionRow, rev_id)
        if rev is None or (rev.scope, rev.type, rev.name) != (scope, type_, name):
            raise NotFoundException(f"No revision {rev_id} of {type_} {name!r} at {scope}")
        store = _store(request)
        if not store.exists(rev.sha256):
            raise NotFoundException(
                f"Bundle for revision {rev_id} is missing from the server's store")
        return File(path=store.path(rev.sha256), media_type="application/zip",
                    headers={"X-Content-SHA256": rev.sha256})

    @get("/{type_:str}/{name:str}/history")
    async def history(self, scope_id: str, type_: str, name: str, request: Request,
                      db_session: AsyncSession) -> list[dict[str, Any]]:
        _caller(request)
        scope = str((await _target(request, db_session, scope_id))[0])
        _check_item(type_, name)
        item = await _item(db_session, scope, type_, name)
        q = (select(ContentRevisionRow)
             .where(ContentRevisionRow.scope == scope, ContentRevisionRow.type == type_,
                    ContentRevisionRow.name == name)
             .order_by(ContentRevisionRow.id.desc()))
        return [{**_revision_record(rev), "message": rev.message, "agent": rev.agent,
                 "current": rev.id == item.current_revision}
                for rev in (await db_session.execute(q)).scalars()]

    @post("/{type_:str}/{name:str}", status_code=201, guards=[_maintainer_guard])
    async def publish(
        self, scope_id: str, type_: str, name: str, request: Request,
        db_session: AsyncSession,
        data: dict[str, Any] = Body(media_type=RequestEncodingType.MULTI_PART),
    ) -> Response[dict[str, Any]]:
        """Publish a new revision. Maintainer+ on the scope; policy limits unless admin."""
        actor, groups = _caller(request)
        cfg = _cfg(request)
        target, chain = await _target(request, db_session, scope_id)
        scope = str(target)
        _check_item(type_, name)
        role = role_on(target, chain, groups, cfg.facility_grants)
        if not role_at_least(role, "maintainer"):
            raise PermissionDeniedException(f"maintainer role required on {scope}")

        try:
            manifest = Manifest.model_validate(json.loads(str(data.get("manifest") or "")))
        except (ValueError, ValidationError) as e:
            raise _unprocessable(f"invalid manifest: {e}") from None
        if (manifest.type, manifest.name) != (type_, name):
            raise _unprocessable("manifest type/name don't match the URL")
        upload = data.get("bundle")
        if not isinstance(upload, UploadFile):
            raise _unprocessable("missing bundle file")

        async def chunks():
            while chunk := await upload.read(_CHUNK):
                yield chunk

        def check(sha: str, size: int) -> None:
            if sha != manifest.sha256:
                raise _unprocessable("bundle sha256 doesn't match the manifest")
            if not role_at_least(role, "admin"):
                _check_policy(cfg.content, size, manifest)

        # Streamed into a temp file; moved into the store only once the checks pass.
        try:
            sha256, size = await _store(request).put_stream(
                chunks(), max_bytes=cfg.content.hard_max_bundle_bytes, check=check)
        except BundleTooLarge:
            raise _too_large(_size_cap_text(cfg.content.hard_max_bundle_bytes)) from None

        item = await db_session.get(ContentItemRow, (scope, type_, name))
        base = item.current_revision if item is not None else None
        if base is not None:
            current = await db_session.get(ContentRevisionRow, base)
            if current is not None and current.sha256 == sha256:
                # A retry after a lost response: nothing new to record. The bytes were
                # stored above (a no-op when present), so re-publishing repairs a lost file.
                return Response(content=_publish_record(scope, type_, name, current),
                                status_code=200)

        rev = ContentRevisionRow(
            scope=scope, type=type_, name=name, sha256=sha256, size=size,
            manifest=manifest.model_dump(), published_by=actor, author=manifest.author,
            message=manifest.message, agent=manifest.agent or _is_agent(request),
        )
        db_session.add(rev)
        await db_session.flush()
        if item is None:
            db_session.add(ContentItemRow(scope=scope, type=type_, name=name,
                                          current_revision=rev.id))
        elif not await _move_pointer(db_session, scope, type_, name, base, rev.id):
            await db_session.rollback()
            raise _conflict()
        add_audit(db_session, scope=scope, key=f"content:{type_}/{name}", action="publish",
                  old=await _audit_rev(db_session, base), new={"revision": rev.id, "sha256": sha256},
                  actor=actor,
                  agent=rev.agent)
        try:
            await db_session.commit()
        except IntegrityError:  # another worker created the item first
            await db_session.rollback()
            raise _conflict() from None
        await _publish(request, CONTENT_SUBJECT,
                       {"scope": scope, "type": type_, "name": name, "revision": rev.id})
        return Response(content=_publish_record(scope, type_, name, rev), status_code=201)

    async def _maintainer_item(self, request: Request, db_session: AsyncSession,
                               scope_id: str, type_: str, name: str):
        actor, groups = _caller(request)
        target, chain = await _target(request, db_session, scope_id)
        _check_item(type_, name)
        if not role_at_least(role_on(target, chain, groups, _cfg(request).facility_grants),
                             "maintainer"):
            raise PermissionDeniedException(f"maintainer role required on {target}")
        item = await _item(db_session, str(target), type_, name)
        return actor, str(target), item

    async def _point(self, request: Request, db_session: AsyncSession, actor: str,
                     scope: str, type_: str, name: str, item: ContentItemRow,
                     new: int | None, action: str) -> dict[str, Any]:
        """Move the item's pointer to ``new`` (None = retracted), audited and announced."""
        old = item.current_revision
        record = {"scope": scope, "type": type_, "name": name, "revision": new}
        if old == new:
            return record  # nothing changed: no audit, no event
        if not await _move_pointer(db_session, scope, type_, name, old, new):
            await db_session.rollback()
            raise _conflict()
        add_audit(db_session, scope=scope, key=f"content:{type_}/{name}", action=action,
                  old=await _audit_rev(db_session, old), new=await _audit_rev(db_session, new),
                  actor=actor, agent=_is_agent(request))
        await db_session.commit()
        await _publish(request, CONTENT_SUBJECT, record)
        return record

    @post("/{type_:str}/{name:str}/retract", status_code=200)
    async def retract(self, scope_id: str, type_: str, name: str, request: Request,
                      db_session: AsyncSession) -> dict[str, Any]:
        """Take an item down; its revisions stay in history."""
        actor, scope, item = await self._maintainer_item(request, db_session, scope_id,
                                                         type_, name)
        _check_if_match(request, item)
        return await self._point(request, db_session, actor, scope, type_, name, item,
                                 None, "retract")

    @post("/{type_:str}/{name:str}/restore", status_code=200)
    async def restore(self, scope_id: str, type_: str, name: str, data: RestoreBody,
                      request: Request, db_session: AsyncSession) -> dict[str, Any]:
        """Make one of this item's earlier revisions current again."""
        actor, scope, item = await self._maintainer_item(request, db_session, scope_id,
                                                         type_, name)
        _check_if_match(request, item)
        rev = await db_session.get(ContentRevisionRow, data.revision)
        if rev is None or (rev.scope, rev.type, rev.name) != (scope, type_, name):
            raise _unprocessable(f"revision {data.revision} is not a revision of this item")
        if not _store(request).exists(rev.sha256):
            raise _unprocessable(f"revision {data.revision}'s bundle is missing from the store")
        return await self._point(request, db_session, actor, scope, type_, name, item,
                                 rev.id, "restore")


async def _audit_rev(db_session: AsyncSession, revision: int | None) -> dict[str, Any] | None:
    """Audit form of a pointer value: ``{"revision", "sha256"}``, or None when retracted/none."""
    if revision is None:
        return None
    rev = await db_session.get(ContentRevisionRow, revision)
    return {"revision": revision, "sha256": rev.sha256 if rev is not None else None}


def _publish_record(scope: str, type_: str, name: str,
                    rev: ContentRevisionRow) -> dict[str, Any]:
    return {"scope": scope, "type": type_, "name": name, "revision": rev.id,
            "sha256": rev.sha256, "size": rev.size}


async def _move_pointer(db_session: AsyncSession, scope: str, type_: str, name: str,
                        expected: int | None, new: int | None) -> bool:
    """Compare-and-set the item's current revision; False if another writer moved it."""
    current = ContentItemRow.current_revision
    result = await db_session.execute(
        update(ContentItemRow)
        .where(ContentItemRow.scope == scope, ContentItemRow.type == type_,
               ContentItemRow.name == name,
               current.is_(None) if expected is None else current == expected)
        .values(current_revision=new)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def content_controller(policy: ContentPolicy) -> type[ContentController]:
    """The controller with a body limit from this deployment's policy (admins included)."""
    def too_large(_request: Request, _exc: RequestEntityTooLarge) -> Response:
        return Response({"status_code": 413, "detail": _size_cap_text(policy.hard_max_bundle_bytes)},
                        status_code=413)

    return type("ContentController", (ContentController,), {
        "request_max_body_size": policy.hard_max_bundle_bytes + 64 * 1024,
        "exception_handlers": {RequestEntityTooLarge: too_large},
    })
