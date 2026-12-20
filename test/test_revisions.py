# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for steer_core.Data.RevisionTracker (no network)."""

import copy
import importlib.metadata
import json
import logging
import threading
import time

import pytest
import requests

from steer_core.Data import DataManager, RevisionTracker, register_data_backend

LOGGER = "steer_core.Data.revisions"

ANSWER = {
    "opencell": {
        "cathode_materials": {
            "revision": "aaaaaaaaaaaaaaaa",
            "items": {"NMC811": "bbbbbbbbbbbbbbbb", "LFP": "cccccccccccccccc"},
        },
        "processes": {"revision": "dddddddddddddddd", "items": {}},
    },
    "openbess": {
        "containers": {
            "revision": "eeeeeeeeeeeeeeee",
            "items": {"Demo DC container": "ffff"},
        },
    },
    "core-data": {},
}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Server:
    """Answers revisions() from ``answers`` in turn (the last one repeats)."""

    def __init__(self, *answers):
        self.answers = list(answers) or [ANSWER]
        self.calls = 0
        self.kwargs = []  # what each revisions() call was given
        self.gate = None  # a threading.Event to hold a fetch open

    def factory(self):
        return _Client(self)


class _Client:
    def __init__(self, server):
        self.server = server

    def revisions(self, **kwargs):
        server = self.server
        server.calls += 1
        server.kwargs.append(kwargs)
        if server.gate is not None:
            server.gate.wait(5)
        answer = server.answers[min(server.calls, len(server.answers)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return copy.deepcopy(answer)


@pytest.fixture(autouse=True)
def _environment(monkeypatch, isolated_registry):
    for name in ("OPENCELL_ENV", "OPENBESS_ENV"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("OPENCELL_ENV", "production")


@pytest.fixture
def clock():
    return Clock()


def _tracker(server, clock, **kwargs):
    return RevisionTracker(client_factory=server.factory, clock=clock, **kwargs)


def _register_openbess(env_var="OPENBESS_ENV"):
    register_data_backend(
        "openbess",
        tables={"containers"},
        sqlite_module="steer_openbess_data.DataManager",
        env_var=env_var,
    )


class TestLookups:

    def test_table_and_item_revisions(self, production, clock):
        server = Server()
        tracker = _tracker(server, clock)
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
        assert tracker.item("cathode_materials", "NMC811") == "bbbbbbbbbbbbbbbb"
        assert tracker.item("cathode_materials", "LFP") == "cccccccccccccccc"
        assert server.calls == 1

    def test_unknown_answers_none(self, production, clock):
        tracker = _tracker(Server(), clock)
        assert tracker.table("anode_materials") is None
        assert tracker.item("cathode_materials", "Nope") is None
        assert tracker.item("anode_materials", "NMC811") is None

    def test_an_unregistered_table_belongs_to_opencell(self, production, clock):
        assert _tracker(Server(), clock).table("processes") == "dddddddddddddddd"

    def test_a_domain_table_resolves_through_the_registry(self, production, clock):
        _register_openbess()
        tracker = _tracker(Server(), clock)
        assert tracker.table("containers") == "eeeeeeeeeeeeeeee"
        assert tracker.item("containers", "Demo DC container") == "ffff"

    def test_an_unregistered_domain_table_is_not_found_under_opencell(
        self, production, clock
    ):
        # "containers" is unregistered here, so it is looked up under opencell.
        assert _tracker(Server(), clock).table("containers") is None

    @pytest.mark.parametrize(
        "answer",
        [
            {"opencell": []},
            {"opencell": {"cathode_materials": "aaaa"}},
            {"opencell": {"cathode_materials": {"revision": 7, "items": []}}},
            {"opencell": {"cathode_materials": {"items": {"NMC811": 5}}}},
        ],
    )
    def test_a_malformed_entry_answers_none(self, production, clock, answer):
        tracker = _tracker(Server(answer), clock)
        assert tracker.table("cathode_materials") is None
        assert tracker.item("cathode_materials", "NMC811") is None

    def test_a_lookup_never_raises(self, production, clock):
        tracker = _tracker(Server(), clock)
        assert tracker.table(["not", "hashable"]) is None
        assert tracker.item("cathode_materials", ["not", "hashable"]) is None


class TestCaching:

    def test_one_fetch_per_ttl(self, production, clock):
        server = Server(
            ANSWER, {"opencell": {"cathode_materials": {"revision": "new"}}}
        )
        tracker = _tracker(server, clock, ttl=60)
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
        clock.now += 59.9
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
        assert server.calls == 1
        clock.now += 0.1
        assert tracker.table("cathode_materials") == "new"
        assert server.calls == 2

    def test_invalidate_fetches_on_the_next_lookup(self, production, clock):
        server = Server(
            ANSWER, {"opencell": {"cathode_materials": {"revision": "new"}}}
        )
        tracker = _tracker(server, clock)
        tracker.table("cathode_materials")
        tracker.invalidate()
        assert tracker.table("cathode_materials") == "new"
        assert server.calls == 2
        tracker.table("cathode_materials")
        assert server.calls == 2

    def test_snapshot_is_a_copy_of_the_production_domains(self, production, clock):
        tracker = _tracker(Server(), clock)
        snapshot = tracker.snapshot()
        assert snapshot == ANSWER
        snapshot["opencell"]["cathode_materials"]["revision"] = "mutated"
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"


class TestFailures:

    def test_a_failure_keeps_the_last_snapshot_and_backs_off(
        self, production, clock, caplog
    ):
        server = Server(
            ANSWER, ConnectionError("down"), ConnectionError("down"), ANSWER
        )
        tracker = _tracker(server, clock, ttl=60, retry_after=30)
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"

        clock.now += 60
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"  # failed
            assert server.calls == 2
            clock.now += 29
            assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
            assert server.calls == 2  # backing off
            clock.now += 1
            assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"  # failed
            assert server.calls == 3
            clock.now += 30
            assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"  # works
            assert server.calls == 4

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1  # one per streak
        assert "ConnectionError: down" in warnings[0].getMessage()
        assert any("works again" in r.getMessage() for r in caplog.records)

    def test_each_streak_warns_once(self, production, clock, caplog):
        server = Server(OSError("a"), ANSWER, OSError("b"), OSError("c"))
        tracker = _tracker(server, clock, ttl=10, retry_after=5)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert tracker.table("cathode_materials") is None  # nothing fetched yet
            clock.now += 5
            assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
            clock.now += 10
            tracker.table("cathode_materials")
            clock.now += 5
            tracker.table("cathode_materials")
        assert server.calls == 4
        assert [r.getMessage().rsplit(": ", 1)[1] for r in caplog.records] == ["a", "b"]

    def test_the_log_has_no_query_strings(self, production, clock, caplog):
        error = ConnectionError(
            "Max retries exceeded with url: "
            "https://api.example.com/production/revisions?X-Amz-Signature=secret&t=1 "
            "(Caused by timeout)"
        )
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            _tracker(Server(error), clock).table("cathode_materials")
        [record] = caplog.records
        message = record.getMessage()
        assert "secret" not in message
        assert "X-Amz" not in message
        assert "/production/revisions?<redacted> (Caused by timeout)" in message

    def test_invalidate_does_not_skip_the_back_off(self, production, clock):
        server = Server(OSError("down"), ANSWER)
        tracker = _tracker(server, clock, retry_after=30)
        tracker.table("cathode_materials")
        tracker.invalidate()
        assert tracker.table("cathode_materials") is None
        assert server.calls == 1
        clock.now += 30
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"

    @pytest.mark.parametrize("answer", [["not", "a", "dict"], None, "revisions"])
    def test_a_bad_answer_is_a_failure(self, production, clock, caplog, answer):
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert _tracker(Server(answer), clock).table("cathode_materials") is None
        [record] = caplog.records
        assert "not a dict" in record.getMessage()

    def test_a_client_factory_that_raises_is_a_failure(self, production, clock, caplog):
        def factory():
            raise RuntimeError("no client")

        tracker = RevisionTracker(client_factory=factory, clock=clock)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert tracker.table("cathode_materials") is None
            assert tracker.snapshot() == {}
        assert len(caplog.records) == 1

    def test_the_default_client_without_api_url_is_a_failure(
        self, production, clock, monkeypatch, caplog
    ):
        monkeypatch.delenv("API_URL", raising=False)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert RevisionTracker(clock=clock).table("cathode_materials") is None
        [record] = caplog.records
        assert "DataManagerError" in record.getMessage()


class TestConcurrency:

    def test_one_fetch_at_a_time_and_others_answer_from_the_last_snapshot(
        self, production, clock
    ):
        server = Server(
            ANSWER, {"opencell": {"cathode_materials": {"revision": "new"}}}
        )
        tracker = _tracker(server, clock, ttl=60)
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"

        clock.now += 60
        server.gate = threading.Event()
        results = []
        fetcher = threading.Thread(
            target=lambda: results.append(tracker.table("cathode_materials"))
        )
        fetcher.start()
        for _ in range(500):  # wait until the fetch is under way
            if server.calls == 2:
                break
            threading.Event().wait(0.01)
        assert server.calls == 2

        # Meanwhile: no second fetch, the last snapshot answers at once.
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
        assert tracker.item("cathode_materials", "NMC811") == "bbbbbbbbbbbbbbbb"
        assert server.calls == 2

        server.gate.set()
        fetcher.join(5)
        assert results == ["new"]
        assert tracker.table("cathode_materials") == "new"
        assert server.calls == 2

    def test_before_the_first_fetch_completes_others_answer_none(
        self, production, clock
    ):
        server = Server()
        server.gate = threading.Event()
        tracker = _tracker(server, clock)
        fetcher = threading.Thread(target=tracker.table, args=("cathode_materials",))
        fetcher.start()
        for _ in range(500):
            if server.calls == 1:
                break
            threading.Event().wait(0.01)
        assert tracker.table("cathode_materials") is None
        server.gate.set()
        fetcher.join(5)
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
        assert server.calls == 1

    def test_an_invalidate_during_a_fetch_is_not_lost(self, production, clock):
        server = Server(
            ANSWER, {"opencell": {"cathode_materials": {"revision": "new"}}}
        )
        server.gate = threading.Event()
        tracker = _tracker(server, clock)
        fetcher = threading.Thread(target=tracker.table, args=("cathode_materials",))
        fetcher.start()
        for _ in range(500):
            if server.calls == 1:
                break
            threading.Event().wait(0.01)
        tracker.invalidate()  # e.g. this process wrote data after the fetch began
        server.gate.set()
        fetcher.join(5)
        server.gate = None
        assert tracker.table("cathode_materials") == "new"
        assert server.calls == 2

    def test_many_threads_share_one_fetch(self, production, clock):
        server = Server()
        tracker = _tracker(server, clock)
        barrier = threading.Barrier(12)
        results = []

        def look():
            barrier.wait()
            for _ in range(50):
                results.append(tracker.table("cathode_materials"))

        threads = [threading.Thread(target=look) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert server.calls == 1
        assert set(results) <= {None, "aaaaaaaaaaaaaaaa"}
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"


class TestDevelopment:

    @pytest.fixture
    def versions(self, monkeypatch):
        known = {"steer_opencell_data": "0.1.17", "steer_openbess_data": "0.2.0"}

        def version(name):
            if name not in known:
                raise importlib.metadata.PackageNotFoundError(name)
            return known[name]

        monkeypatch.setattr(importlib.metadata, "version", version)
        return known

    def test_dev_tokens_name_the_data_package(self, clock, versions):
        server = Server()
        tracker = _tracker(server, clock)
        token = "dev:steer_opencell_data@0.1.17"
        assert tracker.table("cathode_materials") == token
        assert tracker.item("cathode_materials", "NMC811") == token
        assert tracker.table("processes") == token
        assert tracker.snapshot() == {}
        assert server.calls == 0

    def test_without_the_package_the_token_is_dev(self, clock, monkeypatch):
        def version(name):
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(importlib.metadata, "version", version)
        server = Server()
        tracker = _tracker(server, clock)
        assert tracker.table("cathode_materials") == "dev"
        assert tracker.item("cathode_materials", "NMC811") == "dev"
        assert server.calls == 0

    def test_a_domain_in_development_uses_its_own_package(
        self, clock, monkeypatch, versions
    ):
        _register_openbess()
        monkeypatch.setenv("OPENCELL_ENV", "production")
        monkeypatch.setenv("OPENBESS_ENV", "development")
        server = Server()
        tracker = _tracker(server, clock)
        assert tracker.table("containers") == "dev:steer_openbess_data@0.2.0"
        assert server.calls == 0
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
        assert server.calls == 1
        assert set(tracker.snapshot()) == {"opencell", "core-data"}

    def test_a_domain_in_production_while_opencell_is_in_development(
        self, clock, monkeypatch, versions
    ):
        _register_openbess()
        monkeypatch.setenv("OPENBESS_ENV", "production")
        server = Server()
        tracker = _tracker(server, clock)
        assert tracker.table("cathode_materials") == "dev:steer_opencell_data@0.1.17"
        assert server.calls == 0
        assert tracker.table("containers") == "eeeeeeeeeeeeeeee"
        assert server.calls == 1
        assert set(tracker.snapshot()) == {"openbess"}

    def test_the_registered_opencell_backend_gives_the_same_token(
        self, clock, versions
    ):
        DataManager.register_tables({"cathode_materials"}, {"cell_references"})
        tracker = _tracker(Server(), clock)
        assert tracker.table("cell_references") == "dev:steer_opencell_data@0.1.17"
        assert tracker.table("processes") == "dev:steer_opencell_data@0.1.17"


class TestDefaults:

    def test_the_default_client_is_a_data_manager(self, production, monkeypatch, clock):
        monkeypatch.setenv("API_URL", "https://api.example.com/production")
        clients = []

        def revisions(self, timeout=5.0):
            clients.append((self, timeout))
            return copy.deepcopy(ANSWER)

        monkeypatch.setattr(DataManager, "revisions", revisions)
        assert (
            RevisionTracker(clock=clock).table("cathode_materials")
            == "aaaaaaaaaaaaaaaa"
        )
        [(client, timeout)] = clients
        assert type(client) is DataManager
        assert timeout == 5.0

    def test_negative_durations_are_refused(self):
        with pytest.raises(ValueError):
            RevisionTracker(ttl=-1)
        with pytest.raises(ValueError):
            RevisionTracker(retry_after=-1)

    @pytest.mark.parametrize("timeout", [0, -1])
    def test_a_timeout_must_be_positive(self, timeout):
        with pytest.raises(ValueError, match="timeout"):
            RevisionTracker(timeout=timeout)

    def test_a_zero_ttl_fetches_every_time(self, production, clock):
        server = Server()
        tracker = _tracker(server, clock, ttl=0)
        tracker.table("cathode_materials")
        tracker.table("cathode_materials")
        assert server.calls == 2


class TestTimeout:
    """A fetch waits on the API for ``timeout`` seconds at most (S2)."""

    def test_the_fetch_passes_its_timeout(self, production, clock):
        server = Server()
        _tracker(server, clock).table("cathode_materials")
        assert server.kwargs == [{"timeout": 5.0}]
        server = Server()
        _tracker(server, clock, timeout=1.5).table("cathode_materials")
        assert server.kwargs == [{"timeout": 1.5}]

    def test_no_timeout_calls_a_plain_revisions(self, production, clock):
        class Plain:
            def revisions(self):
                return copy.deepcopy(ANSWER)

        tracker = RevisionTracker(client_factory=Plain, timeout=None, clock=clock)
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"

    def test_a_client_without_the_parameter_fails_loudly(
        self, production, clock, caplog
    ):
        class Plain:
            def revisions(self):
                return copy.deepcopy(ANSWER)

        tracker = RevisionTracker(client_factory=Plain, clock=clock)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert tracker.table("cathode_materials") is None
        [record] = caplog.records
        assert "timeout" in record.getMessage()

    def test_a_hung_api_blocks_one_lookup_per_retry_after(self, production, clock):
        # The coordinator's check, scaled down: the fetching lookup waits about
        # ``timeout``; lookups during the back-off answer at once.
        class Hung:
            calls = 0

            def revisions(self, timeout):
                Hung.calls += 1
                time.sleep(timeout)
                raise requests.Timeout("read timed out")

        tracker = RevisionTracker(
            client_factory=Hung, timeout=0.5, retry_after=30, clock=clock
        )
        durations = []
        for advance in (0, 10, 20):  # the last lookup is 30 s after the failure
            clock.now += advance
            start = time.perf_counter()
            assert tracker.table("cathode_materials") is None
            durations.append(time.perf_counter() - start)
        assert Hung.calls == 2
        assert 0.5 <= durations[0] < 5
        assert durations[1] < 0.25  # backing off: no fetch, no wait
        assert 0.5 <= durations[2] < 5

    def test_the_default_client_sends_the_timeout_not_api_timeout(
        self, production, clock, monkeypatch
    ):
        monkeypatch.setenv("API_URL", "https://api.example.com/production")
        monkeypatch.setenv("API_TIMEOUT", "30")
        sent = []

        def request(session, method, url, **kwargs):
            sent.append((method, url, kwargs["timeout"], kwargs["headers"]))
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps({"revisions": ANSWER}).encode()
            return response

        monkeypatch.setattr(requests.Session, "request", request)
        tracker = RevisionTracker(clock=clock)
        assert tracker.table("cathode_materials") == "aaaaaaaaaaaaaaaa"
        assert sent == [
            ("GET", "https://api.example.com/production/revisions", 5.0, {})
        ]
