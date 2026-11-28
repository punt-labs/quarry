"""Own quarry's vendored repo user-guide and its ``@``-import contract.

The host ``CLAUDE.md`` is user-owned prose: the only mutation any tool may
make is to add or remove a single ``@``-import line pointing at a file the
tool owns entirely. See ``punt-kit/standards/tool-enable-disable.md`` (§ 2.1
host is user-owned, § 2.3 deposit + import, § 2.4 canonical import string).
No marker blocks, no fenced sections, no rendered copies of the guide in
any host file — the ``@``-import composes at read time.
"""

from __future__ import annotations

from importlib.resources import files
from typing import final

__all__ = ["REPO_IMPORT_LINE", "Guidance"]

_GUIDE_RESOURCE = ("quarry.data", "repo-guide.md")

# The canonical repo import line (tool-enable-disable.md § 2.4): forward
# slashes, no ``./`` prefix, no trailing slash, one physical line.
REPO_IMPORT_LINE = "@.punt-labs/quarry/CLAUDE.md"


@final
class Guidance:
    """Read the repo guide shipped with the installed Quarry version."""

    __slots__ = ()

    @staticmethod
    def shipped_text() -> str:
        """Return the guide shipped in the installed package."""
        package, resource = _GUIDE_RESOURCE
        return files(package).joinpath(resource).read_text(encoding="utf-8")

    @staticmethod
    def source() -> str:
        """Identify the package and resource for install diagnostics."""
        package, resource = _GUIDE_RESOURCE
        return f"{package}:{resource}"
