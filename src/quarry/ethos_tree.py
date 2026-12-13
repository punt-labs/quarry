"""Locate the ethos sidecar artifacts on disk above a working directory."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self, final

from quarry.git_marker import GitMarker
from quarry.git_walk import GitWalk
from quarry.git_worktree import WorktreeTop
from quarry.home_paths import QuarryHome
from quarry.path_guard import FOLLOW_SYMLINKS, PathGuard, SealedTree

if TYPE_CHECKING:
    from collections.abc import Iterator

_PUNT_LABS: Final = Path(".punt-labs")
_ETHOS_DIR: Final = _PUNT_LABS / "ethos"
# Ethos reads the repo pin from ``.punt-labs/ethos.yaml`` and falls back to the
# legacy ``.punt-labs/ethos/config.yaml``; quarry tries both at each ancestor in
# that order so it agrees with ethos on which file wins.
_PIN_FILES: Final = (_PUNT_LABS / "ethos.yaml", _ETHOS_DIR / "config.yaml")
# An ethos handle is a lowercase slug. Hook input (``agent_type``) is checked
# against this before it is ever joined into a path, so ``../claude`` or a
# blank can never become a path segment.
_HANDLE_PATTERN: Final = re.compile(r"^[a-z0-9-]{1,64}$")


@final
class EthosTree:
    """Read-only locator for the ethos artifacts that surround a directory.

    Quarry never imports or calls ethos (the dependency is one-way: ethos
    knows nothing of quarry, and quarry only reads the files ethos leaves on
    disk). Two trees hold identities: the *vendored* one at the nearest
    ``.punt-labs/ethos/`` above ``cwd`` — the layer a ``repo-only`` repo
    resolves from — and the *global* one under the operator's home. Ethos also
    resolves read-only bundles under ``~/.punt-labs/ethos/bundles/``; those are
    deliberately not consulted here, so a bundle-only identity reads as
    absent (a known, stated gap rather than a third path to keep in step).
    """

    __slots__ = ("_start",)

    _start: Path

    def __new__(cls, cwd: str | Path) -> Self:
        """Resolve the starting directory for upward ethos-artifact discovery.

        Raises:
            OSError: The starting path cannot be resolved.
            RuntimeError: Resolution encounters a symlink loop.
        """
        self = super().__new__(cls)
        self._start = Path(cwd).resolve()
        return self

    def ancestors(self) -> Iterator[Path]:
        """Yield the start directory, then each parent up to the filesystem root."""
        current = self._start
        while True:
            yield current
            parent = current.parent
            if parent == current:
                return
            current = parent

    def repo_roots(self) -> Iterator[Path]:
        """Yield the checkout root that contains the start, or nothing.

        Ethos reads the repo pin and the vendored sidecar only at the root git
        finds for the working directory (``gitLocate`` in
        ``internal/resolve/resolve.go``); outside a repository it answers from
        the global store alone. So at most one directory is yielded, and the
        operator's home is no special case: it is a root when it is a
        checkout and holds no pin when it is not.

        The directories examined are those git examines (:class:`GitWalk`, a
        port of ``gitenv.WalkEnv``). The first whose ``.git`` git accepts
        (:meth:`GitMarker.is_accepted_by_git`) is the root. Any other present
        ``.git`` ends the walk with nothing yielded: an empty directory, a
        FIFO, a directory without ``HEAD``, ``objects/`` or ``refs/``, a link
        that leads nowhere, a malformed gitfile, or an entry that cannot be
        read. Ethos refuses there too (``walkedPast`` runs
        ``DanglingDotGit`` and ``unacceptedDotGit``, which refuse on every
        existing ``.git`` below the root, in ``internal/resolve/resolve.go``),
        and answers from neither the enclosing repository nor the global store;
        adopting the enclosing checkout's pin would file a capture under an
        identity the session never declared. ``ETHOS_REPO_ROOT`` names the root
        outright when set, as it does for ethos, and the root is the top level
        git reports, which ``core.worktree`` can place above the ``.git``
        directory. The capture ignore check
        (``CheckoutIgnore``) is separate and passes over an empty ``.git`` as
        git does.
        """
        override = self._override_roots()
        return iter(override) if override is not None else self._walked_roots()

    @staticmethod
    def _override_roots() -> tuple[Path, ...] | None:
        """Return the ``ETHOS_REPO_ROOT`` answer, or ``None`` when it is unset.

        Ethos trusts the override over git, but only for a directory holding an
        ethos store. Otherwise it refuses rather than adopting the enclosing
        checkout, so no pin is read: an empty tuple.
        """
        value = os.environ.get("ETHOS_REPO_ROOT", "").strip()
        if not value:
            return None
        root = Path(value)
        try:
            has_store = (root / _ETHOS_DIR).is_dir()
        except OSError:
            # A store that cannot be examined is one ethos cannot use either
            has_store = False
        return (root.resolve(),) if has_store else ()

    def is_refused(self) -> bool:
        """Return whether ethos refuses to resolve a checkout here.

        Distinct from there being none: a ``.git`` that git does not accept, or
        an ``ETHOS_REPO_ROOT`` without a store, makes ethos answer from neither
        the enclosing repository nor the global store, so a caller must not
        fall back to either.
        """
        override = self._override_roots()
        if override is not None:
            return not override
        entry = self._first_entry()
        return entry is not None and not entry[1]

    def _walked_roots(self) -> Iterator[Path]:
        """Yield the top level of the first ``.git`` git accepts, if it is the first."""
        entry = self._first_entry()
        if entry is not None and entry[1]:
            yield WorktreeTop(entry[0], self._start).resolve()

    def _first_entry(self) -> tuple[GitMarker, bool] | None:
        """Return the first present ``.git`` and whether git accepts it, else ``None``.

        The walk ends at the first present entry, accepted or not.
        """
        for ancestor in GitWalk(self._start).directories():
            marker = GitMarker(ancestor)
            if marker.is_present():
                return marker, self._is_accepted(marker)
        return None

    @staticmethod
    def _is_accepted(marker: GitMarker) -> bool:
        """Return whether git accepts *marker*; an unreadable entry is not accepted."""
        try:
            return marker.is_accepted_by_git()
        except (OSError, ValueError):
            return False

    def pin_files(self) -> Iterator[Path]:
        """Yield every candidate repo-pin path.

        Candidates come only from :meth:`repo_roots`: a session is
        attributed to the pin of the checkout it runs in, never to a parent
        directory's or the global tree's. At the root the current
        ``ethos.yaml`` precedes the legacy ``ethos/config.yaml``; the paths are
        candidates, not checked for existence, so the caller decides what an
        absent or malformed file means.
        """
        for root in self.repo_roots():
            for pin in _PIN_FILES:
                yield root / pin

    def nearest(self, relative: Path) -> Path | None:
        """Return the checkout root's *relative* directory, or ``None``.

        ``None`` is the documented "no such sidecar above here" contract — a
        repo without a vendored ethos tree is ordinary, not an error. A
        vendored tree is the one committed in the repository that contains
        ``cwd``, so only :meth:`repo_roots` are searched.
        """
        for root in self.repo_roots():
            candidate = root / relative
            if candidate.is_dir():
                return candidate
        return None

    def vendored_identities(self) -> Path | None:
        """Return the nearest vendored ``identities/`` directory, or ``None``."""
        return self.nearest(_ETHOS_DIR / "identities")

    def missions_dir(self) -> Path | None:
        """Return the nearest ``.punt-labs/ethos/missions/`` directory, or ``None``."""
        return self.nearest(_ETHOS_DIR / "missions")

    def identities_dirs(self) -> tuple[Path, ...]:
        """Return the identity trees to consult: vendored first, then global.

        Only directories that exist are returned, so a caller can iterate
        without re-checking presence.
        """
        return tuple(path for path, _guard in self.identity_trees())

    def identity_trees(self) -> tuple[tuple[Path, PathGuard], ...]:
        """Return each existing identity tree with the guard its files are read under.

        The vendored tree is cloned content and is sealed at its checkout
        root: an identity reached through a symlink is not the repo's. The
        global tree is the operator's own and follows symlinks (dotfile
        managers put them there on purpose). Where ethos refuses the checkout
        (:meth:`is_refused`) it consults neither tree, so none is returned.
        """
        if self.is_refused():
            return ()
        trees: list[tuple[Path, PathGuard]] = []
        vendored = self.vendored_identities()
        if vendored is not None:
            trees.append((vendored, SealedTree(self.checkout_root(vendored))))
        global_tree = self.global_identities()
        if global_tree.is_dir():
            trees.append((global_tree, FOLLOW_SYMLINKS))
        return tuple(trees)

    def identity_exists(self, handle: str) -> bool:
        """Return whether *handle* names a registered identity in either tree.

        The handle is validated as a slug before any path is built; an
        invalid handle is simply "not an identity", never a filesystem probe.
        A vendored ``<handle>.yaml`` that is a symlink does not count: the
        file it points at is wherever the committer chose, and attribution
        must not follow it.
        """
        if not self.is_valid_handle(handle):
            return False
        return any(
            guard.is_regular_file(identities / f"{handle}.yaml")
            for identities, guard in self.identity_trees()
        )

    @classmethod
    def read_sidecar(cls, path: Path) -> str:
        """Read a file under a ``.punt-labs`` sidecar, sealed at its checkout root.

        The sidecar is cloned content: a repo pin, a vendored identity, or a
        mission's YAML that is — or sits below — a symlink is refused inside
        the open (:class:`~quarry.path_guard.SealedTree`), never followed to
        whatever file the committer pointed it at, such as the operator's
        global pin. Absence propagates as ``FileNotFoundError``; a refusal is
        a :class:`~quarry.path_guard.SealedTreeError`, an ``OSError``.
        """
        return SealedTree(cls.checkout_root(path)).read_text(path)

    @staticmethod
    def checkout_root(sidecar: Path) -> Path:
        """Return the checkout that vendors *sidecar* — the parent of ``.punt-labs``.

        ``<repo>/.punt-labs/ethos/<name>`` -> ``<repo>``, and likewise for a
        pin (``<repo>/.punt-labs/ethos.yaml``) or a file deeper in the tree.
        The checkout is the trust boundary for everything under the sidecar:
        the operator chose the checkout, but its contents are cloned and may
        hold a symlink. A path with no ``.punt-labs`` component is a caller
        bug, not a sidecar, and raises ``ValueError``.
        """
        for parent in sidecar.parents:
            if parent.name == _PUNT_LABS.name:
                return parent.parent
        msg = f"{sidecar} is not under a {_PUNT_LABS} sidecar"
        raise ValueError(msg)

    @staticmethod
    def is_valid_handle(handle: str) -> bool:
        """Return whether *handle* is a lowercase slug safe to use as a path leaf."""
        return _HANDLE_PATTERN.fullmatch(handle) is not None

    @staticmethod
    def global_identities() -> Path:
        """Return the operator's global identities directory (may not exist).

        Read from the home directory at call time, not bound at import, so the
        hermetic test HOME redirect applies.
        """
        return QuarryHome.ethos_identities()
