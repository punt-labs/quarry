"""Loop 2: file each frozen mission round as a memory in ``memory-<worker>``.

The client reads the sidecar files and POSTs content; the daemon never reads a
path. Idempotency comes from the document name plus an identity check on the
stored first line, so a re-run never overwrites a round another checkout filed
under the same name. Each body carries a ``Filed state:`` line under its
header, and a round this checkout already filed is re-filed over itself only
when :class:`quarry.mission_refile.Verdict` says to write: the state it composes
is fuller, or the contract's decision overrules a local reflection, or a partly
indexed filing is repaired by a body at least as full. A conflict the sync cannot
settle is an error that ``--force`` overrides. So a re-filing never puts back
less than was stored, and two checkouts that compose different bodies settle
instead of overwriting each other. A first filing is
create-if-absent (``overwrite=False``): the daemon's per-collection writer is
the arbiter when two syncs race.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Self, final

from quarry.api import RememberRequest
from quarry.client import QuarryError
from quarry.memory_types import MemoryType
from quarry.mission_filed import FiledRounds
from quarry.mission_refile import Disposition, Verdict
from quarry.mission_review import CorruptFiledStateError, FiledState
from quarry.mission_store import MissionStore
from quarry.mission_sync_types import MissionSyncOutcome, SyncOptions, SyncTally

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from quarry.client import QuarryClient
    from quarry.mission_records import MissionContract, MissionRound
    from quarry.mission_store import MissionScan
    from quarry.mission_stored import StoredRound

logger = logging.getLogger(__name__)

_SUMMARY_SIGNAL_CHARS = 100


@final
class MissionMemoryComposer:
    """Turn one frozen round into the ``remember`` body that records it.

    Stateless: every method derives from the contract and the round, so the
    CLI and the MCP tool cannot produce different documents for one round.
    """

    __slots__ = ()

    @staticmethod
    def document_name(contract: MissionContract, round_: MissionRound) -> str:
        """Return ``mission-<repo>-<id>-r<n>`` — unique per round across machines."""
        return f"mission-{contract.repo_name}-{contract.mission_id}-r{round_.number}"

    @staticmethod
    def collection(contract: MissionContract) -> str:
        """Return ``memory-<worker>`` — where the round is filed and looked up.

        Named explicitly on both the write and the existence check so the two
        cannot disagree: a show has no handle routing, and an unscoped show
        would report a same-named document in any collection as "filed".
        """
        return f"memory-{contract.worker}"

    @staticmethod
    def header(contract: MissionContract, round_: MissionRound) -> str:
        """Return the first line — the identity key the existence check compares."""
        return (
            f"# Mission {contract.mission_id} — round {round_.number} "
            f"(repo {contract.repo_name}, worker {contract.worker}, "
            f"evaluator {contract.evaluator}, created {contract.created_at})"
        )

    @classmethod
    def compose(
        cls, contract: MissionContract, round_: MissionRound
    ) -> RememberRequest:
        """Return the create-if-absent request, addressed to the worker's memory.

        ``overwrite`` is off: the daemon refuses to replace a document that is
        already stored under the name, so the composed request can never
        clobber another checkout's round. The ``--force`` re-file is the
        sync's decision (:meth:`MissionMemorySync._sync_round`), not the
        composer's — the composer produces one document per round.
        """
        return RememberRequest(
            name=cls.document_name(contract, round_),
            content=cls.document(contract, round_),
            collection=cls.collection(contract),
            format_hint="markdown",
            overwrite=False,
            agent_handle=contract.worker,
            memory_type=MemoryType.OBSERVATION.value,
            summary=cls.summary(contract, round_),
        )

    @classmethod
    def summary(cls, contract: MissionContract, round_: MissionRound) -> str:
        """Return ``<id> r<n> (<repo>): worker <verdict>/<recommendation> — <signal>``.

        The signal is the reflection's first, cut to 100 characters.
        """
        verdict = round_.result.verdict if round_.result else "none"
        recommendation = cls._recommendation(contract, round_)
        line = (
            f"{contract.mission_id} r{round_.number} ({contract.repo_name}): "
            f"worker {verdict}/{recommendation}"
        )
        if round_.reflection and round_.reflection.signals:
            line += f" — {round_.reflection.signals[0][:_SUMMARY_SIGNAL_CHARS]}"
        return line

    @classmethod
    def document(cls, contract: MissionContract, round_: MissionRound) -> str:
        """Render the markdown body (Appendix B of the design)."""
        result = round_.result
        verdict = (
            f"Worker verdict (self-assessed): {result.verdict}, "
            f"confidence {result.confidence:.2f}"
            if result
            else "Worker verdict: none — no result submitted"
        )
        review, *detail = cls._review(contract, round_)
        # The state line sits directly under the header, before any free text,
        # so no heading in the prose can push it off the first page.
        state = FiledState.of(round_).line()
        sections = [cls.header(contract, round_), state, "", verdict, review]
        sections.extend(detail)
        if result:
            if result.open_questions:
                sections.extend(("", "## Open questions (worker)"))
                sections.extend(f"- {q}" for q in result.open_questions)
            sections.extend(("", "## Worker report", result.prose))
        return FiledState.shield("\n".join(sections) + "\n")

    @staticmethod
    def _review(contract: MissionContract, round_: MissionRound) -> list[str]:
        """Render the evaluator's side of the round.

        Three absences read differently. A recorded decision without the full
        reflection means the reflection exists in another checkout, so only
        its public recommendation is filed. No decision under a contract that
        records them means the evaluator never reflected. A contract without
        the authority (older ethos) cannot tell, so it keeps the closing note.
        """
        if (reflection := round_.reflection) is not None:
            return [
                (
                    f"Evaluator reflection: {reflection.recommendation} "
                    f"(converging: {str(reflection.converging).lower()}), "
                    f"authored by {reflection.author}"
                ),
                "",
                "## Reflection signals",
                *(f"- {signal}" for signal in reflection.signals),
                "",
                "## Recommendation",
                f"{reflection.recommendation} — {reflection.reason}",
            ]
        closing = f"mission {contract.status} at round {round_.number}"
        if (decision := round_.decision) is not None:
            return [
                (
                    f"Evaluator reflection: {decision.recommendation}, authored by "
                    f"{decision.author} — submitted; the full reflection is not "
                    "available in this checkout"
                )
            ]
        if round_.decisions.recorded:
            return [f"Evaluator reflection: never submitted — {closing}"]
        return [f"Evaluator reflection: none — {closing}"]

    @staticmethod
    def _recommendation(contract: MissionContract, round_: MissionRound) -> str:
        if round_.reflection:
            return round_.reflection.recommendation
        if round_.decision:
            return round_.decision.recommendation
        return contract.status


@final
class MissionMemorySync:
    """File every frozen round of a scan that the daemon does not already hold."""

    __slots__ = ("_client", "_options")

    _client: QuarryClient
    _options: SyncOptions

    def __new__(cls, client: QuarryClient, options: SyncOptions) -> Self:
        """Bind frozen-round filing to the client and synchronization options."""
        self = super().__new__(cls)
        self._client = client
        self._options = options
        return self

    @classmethod
    def for_repo(
        cls, cwd: Path, client: QuarryClient, options: SyncOptions
    ) -> MissionSyncOutcome:
        """Scan the checkout containing *cwd* and sync it.

        The one entry both the CLI verb and the MCP tool call, so the two
        surfaces cannot build different request sequences from the same files.
        A repo with no missions tree is an empty sync — unless one mission was
        asked for by id, which then cannot be found and must say so.
        """
        store = MissionStore.for_repo(cwd)
        if store is not None:
            return cls(client, options).run(store.scan(options.mission_id))
        tally = SyncTally()
        if options.mission_id:
            tally.record_error(
                f"mission {options.mission_id} not found: "
                f"no .punt-labs/ethos/missions/ above {cwd}"
            )
        return tally.outcome(dry_run=options.dry_run)

    @classmethod
    def requests(cls, scan: MissionScan) -> list[tuple[str, RememberRequest]]:
        """Return ``(header, request)`` for every frozen, non-empty round in order."""
        return [
            cls._compose(contract, round_) for contract, round_ in cls._rounds(scan)
        ]

    def run(self, scan: MissionScan) -> MissionSyncOutcome:
        """File, skip, or record an error for every composed round.

        Every daemon failure — a non-404 on the existence check, a 503 on the
        remember, an unreachable daemon — every stored state line that does
        not parse, and every round whose text cannot be encoded is one error
        line for that round, and the run continues: the rounds already filed
        stay in the tally, and the CLI's exit 1 on errors reports the ones
        that did not.
        """
        tally = SyncTally(scan.errors)
        filed = FiledRounds(self._client)
        for contract, round_ in self._rounds(scan):
            name = MissionMemoryComposer.document_name(contract, round_)
            try:
                header, request = self._compose(contract, round_)
                self._sync_round(header, request, filed, tally)
            except UnicodeEncodeError as exc:
                tally.record_error(
                    f"{name}: text cannot be encoded as UTF-8 ({exc.reason}); "
                    "fix the author, recommendation or report text"
                )
            except QuarryError as exc:
                tally.record_error(f"{name}: {self._describe(exc)}")
            except CorruptFiledStateError as exc:
                tally.record_error(
                    f"{name}: stored filing is unreadable ({exc}); "
                    "rerun with --force to rewrite it"
                )
        return tally.outcome(dry_run=self._options.dry_run)

    @staticmethod
    def _rounds(scan: MissionScan) -> Iterator[tuple[MissionContract, MissionRound]]:
        """Yield every frozen, non-empty round with its contract, in order."""
        for record in scan.missions:
            for round_ in record.frozen_rounds():
                if round_.is_empty:
                    logger.info(
                        "missions: %s round %d has neither result nor reflection; "
                        "skipped",
                        record.contract.mission_id,
                        round_.number,
                    )
                    continue
                yield record.contract, round_

    @staticmethod
    def _compose(
        contract: MissionContract, round_: MissionRound
    ) -> tuple[str, RememberRequest]:
        """Return the round's header and request, raising if its text cannot be sent.

        A lone surrogate in a reflection or result cannot be encoded as UTF-8,
        so it would fail later at the transport, outside any per-round handler.
        """
        request = MissionMemoryComposer.compose(contract, round_)
        request.content.encode()
        request.summary.encode()
        return MissionMemoryComposer.header(contract, round_), request

    def _sync_round(
        self,
        header: str,
        request: RememberRequest,
        filed: FiledRounds,
        tally: SyncTally,
    ) -> None:
        """Record one round's disposition; a daemon failure raises to :meth:`run`.

        A name already filed by this round is re-filed over itself only when the
        state the round composes replaces the stored one
        (:meth:`StoredRound.verdict`), so every re-filing writes the same
        review or a fuller one, and never a thinner or less authoritative one.
        That is also what bounds the unlocked check-then-write: a sync that read
        an older filing and writes late can only write what it composes, which
        is never less than the authority admits, so it cannot replace a fuller
        filing with a thinner one of the same decision. The check is not the
        arbiter for a first filing. Two syncs racing on one name both see it
        absent — a remember returns 202 before its chunks are indexed — so a
        first filing is create-if-absent (``overwrite=False``): the daemon
        re-checks on the collection's single FIFO writer
        (``daemon.ingest_queue``), after the first write has landed, and
        completes the second as a skip. A *different* round under the same name
        from another checkout is thus never replaced and never joined by a
        second chunk set; the collision branch below catches it on the next run,
        when the stored first line no longer matches. The residual is reporting
        only: the losing sync's tally says "filed" for a write the daemon
        skipped. ``overwrite`` is posted only for a name whose stored first line
        already matches this round, so it can never take another checkout's.
        """
        stored = filed.lookup(request.name, request.collection)
        if stored is not None and not stored.holds(header):
            tally.record_error(
                f"name collision: {request.name} holds a different round "
                f"({stored.header!r}) from another checkout; not overwritten"
            )
        else:
            verdict = self._verdict(stored, request)
            if verdict.disposition is Disposition.REFUSE:
                tally.record_error(f"{request.name}: {verdict.reason}")
            elif verdict.disposition is Disposition.KEEP:
                tally.record_skipped(request.name)
            else:
                if not self._options.dry_run:
                    self._client.remember(self._write_mode(request, stored))
                tally.record_filed(request.name)

    def _verdict(
        self,
        stored: StoredRound | None,  # None: the name is not filed yet
        request: RememberRequest,
    ) -> Verdict:
        """Return what to do with *request*; a first filing and ``--force`` write."""
        if stored is None or self._options.force:
            return Verdict(Disposition.WRITE)
        return stored.verdict(FiledState.required(request.content))

    @staticmethod
    def _write_mode(
        request: RememberRequest,
        stored: StoredRound | None,  # None: the name is not filed yet
    ) -> RememberRequest:
        """Return *request* as posted: overwrite only a name this round holds.

        A first filing is create-if-absent even under ``--force``, so the
        daemon still arbitrates a race on an unfiled name.
        """
        if stored is not None:
            return request.model_copy(update={"overwrite": True})
        return request

    @staticmethod
    def _describe(exc: QuarryError) -> str:
        """Return the error line's cause, with the wire status when there is one."""
        if exc.status:
            return f"daemon returned HTTP {exc.status}: {exc.message}"
        return exc.message
