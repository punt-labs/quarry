"""Edit the scoped settings file without disturbing other tools' grants."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Self, final

from quarry.enablement_state import Scope
from quarry.file_lock import FileLock
from quarry.permission_policy import LEGACY_RULES, QUARRY_RULES, PermissionChange
from quarry.safe_paths import SafeRepoPath

if TYPE_CHECKING:
    from collections.abc import Callable


@final
class _RuleList:
    """One ``permissions.<tier>`` list of parsed settings, edited in place.

    A ``permissions`` or tier list of the wrong type is the user's data, so it
    is reported rather than overwritten. A missing tier is created only when
    rules are added, and containers are only written when a rule changes.
    """

    __slots__ = ("_legacy", "_owned", "_rules")

    _rules: list[object]
    _owned: tuple[str, ...]
    _legacy: tuple[str, ...]

    def __new__(
        cls, settings: dict[str, object], tier: str, *, create: bool, source: str
    ) -> Self:
        permissions = settings.setdefault("permissions", {})
        if not isinstance(permissions, dict):
            msg = f"{source} 'permissions' is not an object"
            raise ValueError(msg)
        rules = (
            permissions.setdefault(tier, []) if create else permissions.get(tier, [])
        )
        if not isinstance(rules, list):
            msg = f"{source} 'permissions.{tier}' is not a list"
            raise ValueError(msg)
        self = super().__new__(cls)
        self._rules = rules
        self._owned = QUARRY_RULES[tier]
        self._legacy = LEGACY_RULES.get(tier, ())
        return self

    def add_missing(self) -> tuple[str, ...]:
        """Append each quarry rule of this tier not yet present; return those added."""
        added = tuple(rule for rule in self._owned if rule not in self._rules)
        for rule in sorted(added):
            position = next(
                (
                    i
                    for i, existing in enumerate(self._rules)
                    if isinstance(existing, str) and existing > rule
                ),
                len(self._rules),
            )
            self._rules.insert(position, rule)
        return added

    def remove_present(self) -> tuple[str, ...]:
        """Remove every quarry rule of this tier, legacy included; return those."""
        owned = (*self._owned, *self._legacy)
        removed = tuple(rule for rule in owned if rule in self._rules)
        self._rules[:] = [rule for rule in self._rules if rule not in owned]
        return removed

    def retire_legacy(self) -> tuple[str, ...]:
        """Remove this tier's legacy quarry rules; return those removed."""
        retired = tuple(rule for rule in self._legacy if rule in self._rules)
        self._rules[:] = [rule for rule in self._rules if rule not in self._legacy]
        return retired


@final
class ProjectPermissions:
    """Add or remove :data:`QUARRY_RULES` in one repo's ``.claude/settings.json``.

    The read-modify-write holds a :class:`FileLock` (the file is shared with
    other tools), reads and writes through :class:`SafeRepoPath` so a planted
    symlink cannot redirect it out of the repo, appends in rule order without
    reordering existing entries, and does not write when nothing changes.
    Every other key and rule in the file is preserved.
    """

    __slots__ = ("_file", "_root")

    _file: SafeRepoPath
    _root: Path

    def __new__(cls, root: Path, scope: Scope = Scope.PROJECT) -> Self:
        """Anchor permission edits at the repo's symlink-guarded settings path."""
        self = super().__new__(cls)
        self._root = root
        self._file = SafeRepoPath(root, (".claude", scope.settings))
        return self

    def grant(self) -> PermissionChange:
        """Append each missing quarry rule; return the rules added."""
        return self._update(add=True)

    def revoke(self) -> PermissionChange:
        """Remove every quarry rule; return the rules removed."""
        return self._update(add=False)

    def retire(self, *, prepare: Callable[[Path, Path], object]) -> PermissionChange:
        """Strip only the retired rules, granting nothing.

        *prepare* receives the settings file and its lock file, and runs only
        when a retired rule is present, before either is written. ``changed``
        stays empty, as for the rules a grant retires.
        """
        return self._reported(lambda: self._retire(prepare))

    def _update(self, *, add: bool) -> PermissionChange:
        """Apply the grant or revoke under the lock."""

        def edit() -> PermissionChange:
            if not self._settings_present() and not add:
                return PermissionChange()
            with FileLock.shared(self._file.path):
                return PermissionChange(
                    changed=self._apply(add=add), settings=self._name
                )

        return self._reported(edit)

    def _retire(self, prepare: Callable[[Path, Path], object]) -> PermissionChange:
        if not self._settings_present():
            return PermissionChange()
        # Look before locking: with nothing retired, no file is created.
        if not self._strip_retired(self._read()):
            return PermissionChange()
        path = self._file.path
        prepare(path, path.with_name(f".{path.name}.punt-import.lock"))
        with FileLock.shared(path):
            settings = self._read()
            if self._strip_retired(settings):
                self._write(settings)
        return PermissionChange()

    def _strip_retired(self, settings: dict[str, object]) -> tuple[str, ...]:
        """Remove the retired rules from parsed *settings*; return those removed."""
        return tuple(
            rule
            for tier in LEGACY_RULES
            for rule in _RuleList(
                settings, tier, create=False, source=self._name
            ).retire_legacy()
        )

    def _reported(self, edit: Callable[[], PermissionChange]) -> PermissionChange:
        """Run *edit*, reporting any refusal instead of raising it."""
        if self._root.resolve() == Path.home().resolve():
            return PermissionChange(
                error="the project is the home directory, whose .claude/"
                "settings.json is user-global"
            )
        try:
            return edit()
        except ValueError as exc:
            return PermissionChange(error=str(exc))
        except OSError as exc:
            return PermissionChange(error=exc.strerror or type(exc).__name__)

    def _settings_present(self) -> bool:
        """Return whether ``.claude/settings.json`` exists; refuse a linked dir.

        Runs before the lock is taken: :class:`FileLock` creates its lock file
        in ``.claude/``, so a ``.claude`` symlink would place it outside the
        repo, and a revoke with no settings file must not create ``.claude/``.
        """
        claude = self._file.path.parent
        try:
            if stat.S_ISLNK(os.lstat(claude).st_mode):
                msg = ".claude is a symlink; refusing to edit through it"
                raise ValueError(msg)
            os.lstat(self._file.path)
        except FileNotFoundError:
            return False
        return True

    def _apply(self, *, add: bool) -> tuple[str, ...]:
        """Edit each tier in place and write the file back if a rule changed."""
        settings = self._read()
        tiers = [
            _RuleList(settings, tier, create=add, source=self._name)
            for tier in QUARRY_RULES
        ]
        changed = tuple(
            rule
            for tier in tiers
            for rule in (tier.add_missing() if add else tier.remove_present())
        )
        retired = tuple(rule for tier in tiers for rule in tier.retire_legacy())
        if changed or retired:
            self._write(settings)
        return changed

    @property
    def _name(self) -> str:
        return f".claude/{self._file.path.name}"

    def _write(self, settings: dict[str, object]) -> None:
        self._file.write_atomic(json.dumps(settings, indent=2) + "\n")

    def _read(self) -> dict[str, object]:
        """Return the parsed settings, ``{}`` when absent; refuse a non-object."""
        try:
            data: object = json.loads(self._file.read_text())
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError as exc:
            msg = f"{self._name} is not valid JSON ({exc.msg})"
            raise ValueError(msg) from exc
        if not isinstance(data, dict):
            msg = f"{self._name} is not a JSON object"
            raise ValueError(msg)
        return data
