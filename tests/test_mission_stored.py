"""Behaviour of :class:`quarry.mission_stored.StoredRound`."""

from __future__ import annotations

from quarry.api import RememberRequest
from quarry.mission_stored import StoredRound
from quarry.scrub import scrub

_BODY = "# Mission m-1 — round 1\n\nWorker verdict: pass\n\n## Signals\n\n- one\n"


def _request(content: str) -> RememberRequest:
    return RememberRequest(
        name="mission-quarry-m-1-r1",
        content=content,
        collection="memory-rmh",
        agent_handle="rmh",
        memory_type="observation",
        summary="m-1 r1",
    )


class TestStoredRound:
    def test_header_is_the_first_stored_line(self) -> None:
        assert StoredRound(f"\n  {_BODY}").header == "# Mission m-1 — round 1"

    def test_an_empty_document_has_an_empty_header(self) -> None:
        assert StoredRound("").header == ""

    def test_page_breaks_do_not_make_a_round_stale(self) -> None:
        paged = "# Mission m-1 — round 1\n\nWorker verdict: pass\n## Signals\n- one"
        assert StoredRound(paged).holds(_request(_BODY))

    def test_a_changed_body_is_stale(self) -> None:
        assert not StoredRound(_BODY).holds(_request(f"{_BODY}\n- two\n"))

    def test_the_request_is_compared_as_the_daemon_scrubs_it(self) -> None:
        raw = f"{_BODY}Mail someone@example.com\n"
        scrubbed, counts = scrub(raw)
        assert counts
        assert StoredRound(scrubbed).holds(_request(raw))
        assert not StoredRound(raw).holds(_request(raw))
