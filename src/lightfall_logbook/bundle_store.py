"""Content-addressed storage for shared-content bundles (zip bytes, named by sha256).

The server never opens a bundle; it only stores and serves the bytes. Identical bundles
are stored once.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from collections.abc import AsyncIterable, Callable, Iterable
from pathlib import Path

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class BundleTooLarge(Exception):
    """A streamed bundle exceeded the byte cap."""


class BundleStore:
    def __init__(self, root: Path) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)

    def _path(self, sha256: str) -> Path:
        if not isinstance(sha256, str) or not _SHA256.match(sha256):
            raise ValueError(f"not a sha256 hex digest: {sha256!r}")
        return self._root / sha256[:2] / sha256

    def put(self, data: bytes) -> str:
        """Store ``data``; return its sha256. Storing the same bytes again is a no-op."""
        sha256 = hashlib.sha256(data).hexdigest()
        path = self._path(sha256)
        if path.is_file():
            return sha256
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)  # atomic: readers see the whole file or none
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return sha256

    def path(self, sha256: str) -> Path:
        """Where the bundle with this hash lives (it may not exist)."""
        return self._path(sha256)

    async def put_stream(self, chunks: AsyncIterable[bytes] | Iterable[bytes], *,
                         max_bytes: int,
                         check: Callable[[str, int], None] | None = None) -> tuple[str, int]:
        """Stream ``chunks`` into a temp file in the store, hashing as it goes.

        Returns ``(sha256, size)``. ``check(sha256, size)`` runs before the file is moved
        into place and may raise to refuse it. Exceeding ``max_bytes`` raises
        ``BundleTooLarge``. On any error or refusal nothing is left in the store.
        """
        fd, tmp = tempfile.mkstemp(dir=self._root, suffix=".tmp")
        try:
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(fd, "wb") as fh:
                if hasattr(chunks, "__aiter__"):
                    async for chunk in chunks:
                        size += len(chunk)
                        if size > max_bytes:
                            raise BundleTooLarge(max_bytes)
                        digest.update(chunk)
                        fh.write(chunk)
                else:
                    for chunk in chunks:
                        size += len(chunk)
                        if size > max_bytes:
                            raise BundleTooLarge(max_bytes)
                        digest.update(chunk)
                        fh.write(chunk)
            sha256 = digest.hexdigest()
            if check is not None:
                check(sha256, size)
            path = self._path(sha256)
            path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, path)  # atomic: readers see the whole file or none
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return sha256, size

    def sweep_temp(self, *, max_age: float = 3600) -> int:
        """Delete ``*.tmp`` files older than ``max_age`` seconds; return how many.

        A worker killed mid-upload (SIGKILL, power loss) never runs its cleanup, so its
        temp file stays. Younger files are left: another worker may still be writing one.
        """
        cutoff = time.time() - max_age
        removed = 0
        for tmp in [*self._root.glob("*.tmp"), *self._root.glob("*/*.tmp")]:
            try:
                if tmp.is_file() and tmp.stat().st_mtime < cutoff:
                    tmp.unlink()
                    removed += 1
            except OSError:
                continue  # gone already, or in use; next start tries again
        return removed

    def get(self, sha256: str) -> bytes:
        return self._path(sha256).read_bytes()

    def exists(self, sha256: str) -> bool:
        return self._path(sha256).is_file()
