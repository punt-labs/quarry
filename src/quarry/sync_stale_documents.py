"""Reconcile a collection's stored documents against disk to find deletions."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from quarry.db import ChunkCatalog

if TYPE_CHECKING:
    from collections.abc import Callable

    from quarry.types import LanceDB


@final
class DeleteReconciler:
    """Decide which of a collection's documents a sync should delete.

    Owns the ``(db, collection)`` the two delete-reconcile operations share (the
    PY-OO-7 pattern): the registry-delta path and the LanceDB-vs-disk path.
    """

    __slots__ = ("_collection", "_db", "_root")

    _db: LanceDB
    _collection: str
    _root: Path | None

    def __new__(cls, db: LanceDB, collection: str, *, root: Path | None = None) -> Self:
        """Bind document-deletion decisions to a database and collection."""
        self = super().__new__(cls)
        self._db = db
        self._collection = collection
        self._root = root
        return self

    def to_delete(
        self,
        registry_deletes: list[str],
        *,
        registry_tracked: bool,
        permits: Callable[[Path], bool] | None = None,
    ) -> list[str]:
        """Return the documents to delete this sync, order-stable and deduped.

        A filtered scan can leave retained documents untracked even after indexing
        files elsewhere in the collection. Keep reconciling those scans against
        the catalog so a formerly excluded deletion is found after reactivation.
        """
        if registry_tracked and permits is None:
            return list(dict.fromkeys(registry_deletes))
        return list(dict.fromkeys([*registry_deletes, *self._stale_documents(permits)]))

    def _stale_documents(self, permits: Callable[[Path], bool] | None) -> list[str]:
        """Return document_names for the collection whose file is DEFINITELY gone.

        The registry ``files`` rows are the delta's memory, but a keep-data disable
        deletes them while the chunks live on. On re-adopt the registry is blank,
        so the delta alone cannot prune a file deleted while disabled. This
        reconciles the ACTUAL stored documents against disk; in steady state it
        matches the registry-derived set, so it only ever prunes genuine orphans.

        Check absence at the stored absolute ``document_path``, not at the reconstructed
        path: non-sync documents may only store the basename. For activation filtering,
        also check the lexical sync path, which can own a symlink whose stored target
        is elsewhere. Prune ONLY on definite absence (``FileNotFoundError`` /
        ``NotADirectoryError``); anything unprovable is KEPT (fail-safe) and
        retried next sync — one document's error never aborts the scan.

        A non-absolute ``document_path`` is unprovable and kept: a NULL Arrow value
        stringifies to ``"None"`` (not ``""``) through ``list_documents``, and a
        relative or blank path can't be resolved against a known root here, so
        ``Path.is_absolute`` is the gate — only an absolute path can be proven
        absent.
        """
        stale: list[str] = []
        for doc in ChunkCatalog(self._db).list_documents(self._collection):
            path = str(doc["document_path"])
            name = str(doc["document_name"])
            if not Path(path).is_absolute() or (
                permits is not None
                and not self._permits(Path(path), Path(name), permits)
            ):
                continue
            try:
                os.lstat(path)  # succeeds → present
            except (FileNotFoundError, NotADirectoryError):
                stale.append(name)  # definite absence → prune
            except OSError:  # unreadable / IO error → cannot prove absence → keep
                continue
        return stale

    def _permits(
        self, stored_path: Path, name: Path, permits: Callable[[Path], bool]
    ) -> bool:
        """Check the stored target and the sync document's lexical owner."""
        return permits(stored_path) and (
            self._root is None
            or name.is_absolute()
            or ".." in name.parts
            or permits(self._root / name)
        )
