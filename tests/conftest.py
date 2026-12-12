from __future__ import annotations

import tempfile
from collections.abc import Callable, Generator
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from quarry._stdlib import load_hook_config
from quarry.config import Settings
from quarry.db import Database
from quarry.db.storage import get_db
from quarry.db_pointer import SELECTION
from quarry.ethos_tree import EthosTree
from quarry.git_marker import GitMarker
from quarry.ingestion.backends import clear_caches
from quarry.types import LanceDB
from tests.fakes import FakeEmbeddingBackend, FakeResolver
from tests.hermetic_env import ENV, ProductionTreeGuard
from tests.inert_git import scratch_repository

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _pytest_tmp_base() -> Path:
    """Return a temp base for ``tmp_path`` that no repository encloses.

    Tests build simulated project roots via ``tmp_path``.  Two things must not
    sit above them.  The workspace exports ``TMPDIR=$PWD/.tmp``, whose repo
    scratch the guard refuses (DES-045).  And a base inside this repository
    lets every walk up from a project root reach the repository's own enabled
    marker, while a stamped ``.git`` at the base changes what git and the
    watcher answer for every test below it.  A home-cache base has no checkout
    above it, which is the layout the tests are written for.
    """
    return Path.home() / ".cache" / "quarry-pytest"


@pytest.fixture()
def unpinned_root() -> Generator[Path]:
    """Yield a repository root with no ethos sidecar in ANY ancestor directory.

    The root carries a ``.git`` marker, so
    :class:`~quarry.ethos_tree.EthosTree` and the ethos pin lookup end their
    ancestor walk at it. Without that boundary a walk from the root would
    climb past the session HOME toward the operator's real home, which holds
    the global ethos tree a test asserting "no ethos here" must not reach.
    The root lives directly under the redirected session HOME and is removed
    afterwards; unlike ``tmp_path`` it is a repository root by construction.
    """
    with scratch_repository(Path.home()) as root:
        yield root


def pytest_configure(config: pytest.Config) -> None:
    """Point pytest's temp base at a guard-permitted directory (DES-045).

    Overriding ``tempfile.tempdir`` (not ``--basetemp``) preserves pytest's
    ``pytest-of-<user>/pytest-<n>`` rotation and its concurrency safety. The
    base pytest will actually use (``--basetemp`` when given) must sit in no
    repository and reach no ethos tree.
    """
    explicit = config.option.basetemp
    base = Path(explicit).resolve() if explicit else _pytest_tmp_base()
    if not explicit:
        base.mkdir(parents=True, exist_ok=True)
    if marker := GitMarker.nearest(base, include_parents=True):
        msg = f"the pytest temp base {base} sits inside a repository at {marker.path}"
        raise pytest.UsageError(msg)
    if reachable := _ethos_trees_above(base):
        msg = f"the pytest temp base {base} can reach an ethos tree at {reachable}"
        raise pytest.UsageError(msg)
    if not explicit:
        tempfile.tempdir = str(base)


def _ethos_trees_above(base: Path) -> Path | None:  # None: no ethos tree to read
    """Return an ethos pin or vendored tree a walk from *base* would read, if any.

    A test project walks up from the base looking for the repository's ethos
    pin and vendored identities.  Anything the walk can read above the base is
    state a test would then read or rewrite, so none may be there.
    """
    tree = EthosTree(base)
    pins = (pin for pin in tree.pin_files() if pin.exists())
    return next(pins, None) or tree.vendored_identities()


# Environment variables that .envrc / shell may set and that pydantic-settings
# would otherwise silently inject into Settings instances created in tests.
_QUARRY_ENV_VARS = (
    "EMBEDDING_DIMENSION",
    "EMBEDDING_MODEL",
    "LANCEDB_PATH",
    "LOG_PATH",
    "QUARRY_API_KEY",
    "QUARRY_PROVIDER",
    "REGISTRY_PATH",
)
# QUARRY_ROOT is deliberately absent: ``tests.hermetic_env`` points it at the
# session home, and stripping it would send every Settings() back to the real
# ``~/.punt-labs/quarry/data`` -- away from isolation, not toward it.


@pytest.fixture(autouse=True)
def _no_remote_config() -> Generator[None]:
    """Prevent tests from reading the real mcp-proxy config on disk.

    ``TargetResolver.resolve`` reads ``read_proxy_config`` for the stored-remote
    tier; returning ``{}`` keeps resolution on the loopback default unless a test
    patches the resolver itself.
    """
    with patch("quarry.client.resolver.read_proxy_config", return_value={}):
        yield


@pytest.fixture(autouse=True)
def _isolate_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip related to Quarry env vars so tests get deterministic Settings defaults.

    Without this, .envrc exports leak into every Settings() call, causing
    spurious failures when the test assumes the code-level default.
    """
    for var in _QUARRY_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def real_embedding_factory() -> None:
    """Request this to keep the real embedding factory in place.

    For the factory's own unit tests, which assert on what
    ``get_embedding_backend`` builds and supply their own ONNX-session mocks.
    Distinct from ``@pytest.mark.embedding``: this opts out of the fake but
    stays in the default run and still may not load a real model.
    """
    return


@pytest.fixture(autouse=True)
def _fake_embedding_backend(request: pytest.FixtureRequest) -> Generator[None]:
    """Install the shared fake at the embedding factory, unless opted out.

    Three symbols are replaced, not two, and the third is the one that does the
    work.  Both ``quarry.ingestion.streaming`` and ``quarry.http_resources``
    bind their factory with ``from quarry.ingestion.backends import ...`` at
    module scope, so patching the factory module alone leaves those bound names
    on the real implementation.  ``OnnxEmbeddingBackend`` is imported inside
    ``new_embedding_backend`` and therefore resolves per call, which makes it
    the one point every route -- cached, fresh, current, or added tomorrow --
    passes through.

    A test carrying ``@pytest.mark.embedding`` gets the real factory. The cache
    is cleared on both edges so a real backend built by such a test cannot be
    handed to the next one.
    """
    keeps_real_factory = (
        request.node.get_closest_marker("embedding") is not None
        or "real_embedding_factory" in request.fixturenames
    )
    if keeps_real_factory:
        clear_caches()
        yield
        clear_caches()
        return

    clear_caches()
    with (
        patch(
            "quarry.ingestion.backends.get_embedding_backend",
            FakeEmbeddingBackend.for_settings,
        ),
        patch("quarry.ingestion.backends.new_embedding_backend", FakeEmbeddingBackend),
        patch("quarry.embeddings.OnnxEmbeddingBackend", FakeEmbeddingBackend),
    ):
        yield
    clear_caches()


@pytest.fixture(autouse=True)
def _forbid_real_model_load(request: pytest.FixtureRequest) -> Generator[None]:
    """Fail loudly on an unmarked test that reaches a real ONNX session.

    The fake prevents the load; this proves the prevention holds. Without it a
    refactor that moves the factory turns "410 MB was loaded" back into a silent
    cost that leaves the test passing.
    """
    if request.node.get_closest_marker("embedding") is not None:
        yield
        return

    def _refuse(*args: object, **kwargs: object) -> object:
        del args, kwargs
        msg = (
            f"{request.node.nodeid} loaded a real ONNX model. Mark it with "
            "@pytest.mark.embedding if that is intended (it costs 410 MB and "
            "is deselected by default), or route it through the fake backend."
        )
        raise AssertionError(msg)

    with patch("onnxruntime.InferenceSession", _refuse):
        yield


@pytest.fixture(autouse=True)
def _fake_dns(request: pytest.FixtureRequest) -> Generator[None]:
    """Resolve hostnames from a fake, so the suite makes no DNS query.

    quarry's fetch gate resolves every candidate URL before allowing a fetch,
    which made a real outbound lookup per check: the suite failed whenever DNS
    blipped, and a suite that fails when the network moves is not hermetic
    however carefully its filesystem is isolated.

    The SSRF policy itself is untouched and still fully tested — only the socket
    call goes. A test asserting on the policy's rejections patches this same
    seam with the address it wants classified, and that patch nests inside this
    one and wins.

    ``@pytest.mark.network`` opts a test back out to the real resolver.
    """
    if request.node.get_closest_marker("network") is not None:
        yield
        return
    with patch("quarry.url_safety.socket_module.getaddrinfo", FakeResolver()):
        yield


@pytest.fixture(autouse=True)
def _reset_database_selection() -> Generator[None]:
    """Leave no database selection behind for the next test.

    ``SELECTION`` stands for a process-global choice, and its persisted half is
    a real file under the session home. Without this, a test that selects a
    database silently changes what its successors resolve to.

    The session pointer is resolved at *setup*, before the test can relocate the
    root. A path resolved only at teardown depends on whether ``monkeypatch``
    has already restored ``QUARRY_ROOT``, which pytest does not order against
    this fixture — so it could look under the wrong root and leave the real
    pointer in place. Both paths are removed, since a test may have written
    under either.
    """
    session_pointer = SELECTION.path
    yield
    SELECTION.override("")
    for pointer in {session_pointer, SELECTION.path}:
        pointer.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _guard_production_tree() -> Generator[None]:
    """Fail the test that writes to the operator's real quarry tree.

    Runs unconditionally, including in CI where ``HOME`` differs but the same
    path must stay untouched.  One stat per test, down from three: the other two
    watched files are written constantly by the daemon and its clients, so they
    reported those processes rather than breaches (see ``ProductionTreeGuard``).
    """
    guard = ProductionTreeGuard(ENV.real_tree)
    yield
    if breaches := guard.changed():
        pytest.fail("wrote to the production quarry tree:\n" + "\n".join(breaches))


@pytest.fixture(autouse=True)
def _force_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force quarry's rich consoles to emit plain, ANSI-free CLI output.

    ``CliRunner`` captures output through a pipe, so rich would normally
    disable color on its own. But each ``Console(stderr=True)`` in
    ``src/quarry`` is built with ``force_terminal=None`` and holds a live
    ``os.environ`` reference: rich re-reads ``FORCE_COLOR`` at *render* time,
    not at construction. So a color-forcing ambient env makes these consoles
    emit ANSI escapes into the captured output at print time, breaking the
    plain substring assertions. Deleting the env var at runtime does not help
    — rich re-reads it on the next render. Replacing each console with one
    pinned to ``force_terminal=False, no_color=True`` defeats that render-time
    re-read, making the gate color-deterministic regardless of the shell.

    Every ``rich.console.Console`` holds a live reference to ``os.environ`` and
    reads ``NO_COLOR`` at *render* time, so setting it here makes every console
    (including the one ``CliPlumbing`` injected into each command group) emit
    plain output — no per-object patching needed.  Typer is not patched: every
    ``typer.Typer`` app sets ``rich_markup_mode=None``, so it renders through
    click's plain formatter, never ``rich_utils``.
    """
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setattr(
        "quarry.__main__.err_console",
        Console(stderr=True, no_color=True, force_terminal=False),
    )


@pytest.fixture(scope="session")
def embedding_model_name() -> str:
    return "Snowflake/snowflake-arctic-embed-m-v1.5"


@pytest.fixture(scope="session")
def _warm_embedding_model(embedding_model_name: str) -> None:
    """Load ONNX embedding model once per session."""
    from quarry.ingestion.backends import get_embedding_backend

    settings = Settings(embedding_model=embedding_model_name)
    get_embedding_backend(settings).embed_texts(["warm up"])


@pytest.fixture()
def integration_settings(
    embedding_model_name: str, _warm_embedding_model: None
) -> Settings:
    """Settings with real embedding model."""
    return Settings(embedding_model=embedding_model_name)


@pytest.fixture()
def lance_db(tmp_path: Path) -> LanceDB:
    return get_db(tmp_path / "db")


@pytest.fixture()
def database(lance_db: LanceDB) -> Database:
    """Database facade wrapping the test ``lance_db`` connection."""
    return Database(lance_db)


@pytest.fixture
def confined_config_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> list[str]:
    """Fail a test that renders a session note from a directory outside the sandbox.

    The note reads real project configs; a fixed path such as ``/p`` would read
    whatever a host keeps there.  Returns the directories read.
    """
    sandbox = tmp_path_factory.getbasetemp().resolve()
    real = load_hook_config
    seen: list[str] = []

    def guarded(directory: str) -> object:
        seen.append(directory)
        inside = Path(directory).resolve().is_relative_to(sandbox)
        assert inside, f"config read outside the test sandbox: {directory}"
        return real(directory)

    monkeypatch.setattr("quarry.session_marker_policy.load_hook_config", guarded)
    return seen


@pytest.fixture
def p(tmp_path: Path) -> str:
    """Return a project root under the test sandbox, never a fixed path."""
    return str(tmp_path / "p")


@pytest.fixture
def opt_out() -> Callable[[Path], str]:
    """Return a function that writes ``session_sync: false`` under a directory.

    The function returns the directory as a string, the form markers take.
    """

    def write(directory: Path) -> str:
        config = directory / ".punt-labs/quarry/config.md"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("---\nauto_capture:\n  session_sync: false\n---\n")
        return str(directory)

    return write
