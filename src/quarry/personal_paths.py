"""Protect personal enablement paths without modifying shared ignore rules."""

from __future__ import annotations

from pathlib import Path
from typing import Self, final

from quarry.atomic_file import AtomicFile
from quarry.checkout_ignore import CheckoutIgnore
from quarry.file_lock import FileLock
from quarry.git_checkout_query import GitCheckoutQuery


@final
class PersonalPaths:
    """Preflight personal targets and seed the checkout's Git-local exclusions."""

    __slots__ = ("_root",)

    _root: Path

    _RULES = (
        "/.punt-labs/local/",
        "/CLAUDE.local.md",
        "/.claude/settings.local.json",
        ".*.punt-import.lock",
    )

    def __new__(cls, root: Path) -> Self:
        """Bind personal path checks to one activation root."""
        self = super().__new__(cls)
        self._root = root
        return self

    def verify(self, *targets: Path) -> bool:
        """Refuse links and tracked targets before creating any personal files."""
        relative = tuple(self._relative_path(target) for target in targets)
        result = GitCheckoutQuery.read(self._root, "rev-parse", "--show-toplevel")
        if result is None:
            return False
        checkout = Path(result).resolve()
        tracked = GitCheckoutQuery.read(self._root, "ls-files", "-z", "--", *relative)
        if tracked is None:
            msg = f"cannot verify personal paths against Git's index: {self._root}"
            raise ValueError(msg)
        if tracked:
            msg = f"personal-scope path is tracked: {tracked.split(chr(0))[0]}"
            raise ValueError(msg)
        if CheckoutIgnore.covers(self._root, relative, include_parents=True):
            return False
        changed = self._exclude(checkout)
        self._verify_ignored(relative)
        return changed

    def _verify_ignored(self, relative: tuple[str, ...]) -> None:
        for path in relative:
            if not CheckoutIgnore.covers(self._root, (path,), include_parents=True):
                msg = f"personal-scope path is not ignored: {self._root / path}"
                raise ValueError(msg)

    def _relative_path(self, target: Path) -> str:
        if target.resolve() != target:
            msg = f"refusing personal-scope operation through symlink: {target}"
            raise ValueError(msg)
        return target.relative_to(self._root).as_posix()

    def _exclude(self, checkout: Path) -> bool:
        path = GitCheckoutQuery.read(
            self._root,
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "info/exclude",
        )
        if not path:
            msg = f"cannot find Git's local exclude file for {self._root}"
            raise ValueError(msg)
        prefix = self._root.relative_to(checkout).as_posix()
        rules = tuple(
            f"/{prefix}{rule}" if prefix != "." and rule.startswith("/") else rule
            for rule in self._RULES
        )
        exclude = AtomicFile(Path(path))
        with FileLock.shared(exclude.path):
            content = exclude.read()
            missing = [rule for rule in rules if rule not in content.splitlines()]
            if not missing:
                return False
            separator = "\n" if content and not content.endswith("\n") else ""
            exclude.replace(content + separator + "\n".join((*missing, "")))
            return True
