"""Whether a sync writes, keeps, or refuses to touch an already filed round.

Two checkouts filing one round compose different bodies, so a sync that
finds the round filed must decide between three things: write its own body
over the stored one, keep the stored one, or refuse and say why. The rules,
in the order they apply:

* Two contract filings that record different decisions never overwrite each
  other: the checkouts disagree about the contract itself, and the one that
  is behind must pull. That is a refusal.
* A composed round with no review never replaces a stored review, and a
  local reflection never replaces what the contract decided.
* A local reflection replaces a stored local reflection only when it is
  fuller, so the first one filed stays until ``--force``.
* The contract's decision overrules a stored filing that is not the
  contract's, but only when it carries at least the stored filing's worker
  result: it never trades a result for a decision. Otherwise this checkout
  lacks results the other one had, and that is a refusal.
* Everything else is replaced exactly when it is fuller, where fuller means
  a worker result first, then a review (full over decision over none).

A stored filing the daemon indexed only partly is repaired by a body at
least as full, and refused otherwise: the pages that did land hold content
this body cannot restore.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Self, final

from quarry.mission_review import FiledState

if TYPE_CHECKING:
    from quarry.mission_sync_types import SyncTally

_CONFLICT = (
    "stored contract decision differs from this checkout's contract; "
    "pull the latest contract or rerun with --force"
)
_LACKS_RESULT = (
    "the contract decision changed but this checkout lacks the worker result; "
    "pull the worker results or rerun with --force"
)
_PARTLY_INDEXED = (
    "stored filing is partly indexed and this checkout cannot repair it "
    "without losing content; rerun with --force"
)
# Sources a checkout that predates recorded decisions files under, and those
# a checkout that read them files under: the second outranks the first.
_LOCAL = frozenset({"reflection", "unrecorded"})
_RECORDED = frozenset({"contract", "none"})
_PARTLY_INDEXED_OTHER = (
    "stored filing is partly indexed and records a different review than this "
    "checkout's; rerun with --force"
)
_LOST_FIRST_PAGE = (
    "first page not indexed yet; owner cannot be verified; rerun later or use --force"
)


class Disposition(Enum):
    """What a sync does with a filed round."""

    WRITE = "write"
    KEEP = "keep"
    REFUSE = "refuse"


@final
@dataclass(frozen=True, slots=True)
class Verdict:
    """A disposition and, for a refusal, the reason to report."""

    disposition: Disposition
    reason: str = ""

    def settle(self, tally: SyncTally, name: str) -> bool:
        """Record a refusal or a skip for *name*; return whether to write it."""
        if self.disposition is Disposition.REFUSE:
            tally.record_error(f"{name}: {self.reason}")
        elif self.disposition is Disposition.KEEP:
            tally.record_skipped(name)
        return self.disposition is Disposition.WRITE

    @classmethod
    def write(cls) -> Self:
        """Return the plain instruction to write: a first filing or ``--force``."""
        return cls(Disposition.WRITE)

    @classmethod
    def unreadable(cls, detail: str) -> Self:
        """Return the refusal for a stored state line that does not parse."""
        return cls(
            Disposition.REFUSE,
            f"stored filing is unreadable ({detail}); rerun with --force to rewrite it",
        )

    @classmethod
    def lost_first_page(cls) -> Self:
        """Return the refusal for a filing whose owner cannot be read."""
        return cls(Disposition.REFUSE, _LOST_FIRST_PAGE)

    @classmethod
    def against(cls, stored_page: str, composed: FiledState, *, complete: bool) -> Self:
        """Return the verdict for *composed* against a stored first page.

        A state line that does not parse is a refusal that names ``--force``,
        not a crash: the filing cannot be compared, only rewritten. One the
        daemon's hostname redaction turned into this very state is not
        corrupt: it is settled.
        """
        try:
            stored = FiledState.read(stored_page)
        except FiledState.CorruptError as exc:
            if composed.redacts_to(exc.line):
                # The daemon's own scrub of this very state: settled, unless
                # the filing still lacks pages.
                return cls(Disposition.KEEP if complete else Disposition.WRITE)
            return cls.unreadable(str(exc))
        return cls.between(composed, stored, complete=complete)

    @classmethod
    def between(
        cls,
        composed: FiledState,
        stored: FiledState | None,  # None: a body with no state line at all
        *,
        complete: bool,
    ) -> Self:
        """Return what to do when *composed* meets the *stored* filing."""
        verdict = cls._on_authority(composed, stored)
        if complete:
            return verdict or cls._on_rank(composed, stored)
        return cls._on_repair(composed, stored, verdict)

    @classmethod
    def _on_repair(
        cls,
        composed: FiledState,
        stored: FiledState | None,
        authority: Self | None,  # None: authority rules do not decide
    ) -> Self:
        """Return the verdict for a partly indexed filing."""
        if stored is None:
            return cls(Disposition.WRITE)
        if authority is not None and authority.reason == _CONFLICT:
            return authority
        if authority is not None or composed.rank < stored.rank:
            return cls(Disposition.REFUSE, _PARTLY_INDEXED)
        if cls._swaps_review(composed, stored):
            return cls(Disposition.REFUSE, _PARTLY_INDEXED_OTHER)
        return cls(Disposition.WRITE)

    @staticmethod
    def _swaps_review(composed: FiledState, stored: FiledState) -> bool:
        """Return whether *composed* would put another review over a stored one.

        A filing with no review has no evaluator notes to displace, and one
        with an unknown digest cannot be told apart from *composed*.
        """
        return (
            bool(stored.digest)
            and stored.review != "none"
            and not composed.same_decision(stored)
        )

    @classmethod
    def _on_authority(
        cls,
        composed: FiledState,
        stored: FiledState | None,
    ) -> Self | None:  # None: authority does not block; fullness decides
        """Return the verdict that authority alone fixes, if any."""
        if stored is None:
            return None
        both_contract = composed.source == stored.source == "contract"
        if both_contract and not composed.same_decision(stored):
            return cls(Disposition.REFUSE, _CONFLICT)
        if composed.review == "none" and stored.review != "none":
            return cls(Disposition.KEEP)
        if composed.source in _LOCAL and stored.source in _RECORDED:
            return cls(Disposition.KEEP)
        return None

    @classmethod
    def _on_rank(
        cls,
        composed: FiledState,
        stored: FiledState | None,
    ) -> Self:
        """Return the verdict when fullness decides, for a complete filing."""
        if stored is None:
            # A body with no state line is replaced only by the fullest review
            # or by the contract's decision.
            news = composed.review == "full" or composed.source == "contract"
            return cls(Disposition.WRITE if news else Disposition.KEEP)
        if composed.source == "contract" and stored.source != "contract":
            return cls._overrule(composed, stored)
        return cls(
            Disposition.WRITE if composed.rank > stored.rank else Disposition.KEEP
        )

    @classmethod
    def _overrule(cls, composed: FiledState, stored: FiledState) -> Self:
        """Return the verdict for a contract decision meeting a non-contract filing."""
        if composed.same_decision(stored):
            keeps = composed.rank < stored.rank
            return cls(Disposition.KEEP if keeps else Disposition.WRITE)
        if composed.has_result >= stored.has_result:
            return cls(Disposition.WRITE)
        return cls(Disposition.REFUSE, _LACKS_RESULT)
