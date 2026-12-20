# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for steer_core.Data.registry and the client seam (steer_core.Data.client)."""

import copy
import dataclasses
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import steer_core.Data as Data
from steer_core.Data import (
    DataBackend,
    backend_for_domain,
    backend_for_table,
    current_client,
    is_development,
    register_data_backend,
    registered_domains,
    unregister_data_backend,
    use_client,
)

OPENBESS_TABLES = {"containers", "cell_defaults", "pcs_defaults"}


@pytest.fixture(autouse=True)
def _isolated(isolated_registry):
    """Every test here starts from, and leaves, the registry as it found it."""


def _openbess(**overrides):
    kwargs = dict(
        tables=OPENBESS_TABLES,
        sqlite_module="steer_openbess_data.DataManager",
        env_var="OPENBESS_ENV",
    )
    kwargs.update(overrides)
    return register_data_backend("openbess", **kwargs)


class TestRegister:

    def test_it_returns_the_backend(self):
        backend = _openbess()
        assert isinstance(backend, DataBackend)
        assert backend.domain == "openbess"
        assert backend.tables == frozenset(OPENBESS_TABLES)
        assert isinstance(backend.tables, frozenset)
        assert backend.sqlite_module == "steer_openbess_data.DataManager"
        assert backend.sqlite_lookup == "where"
        assert backend.env_var == "OPENBESS_ENV"

    def test_every_table_routes_under_the_domain_by_default(self):
        backend = _openbess()
        assert dict(backend.routes) == {table: "openbess" for table in OPENBESS_TABLES}

    def test_a_table_can_have_its_own_route(self):
        backend = _openbess(routes={"containers": "openbess/equipment"})
        assert backend.routes["containers"] == "openbess/equipment"
        assert backend.routes["cell_defaults"] == "openbess"

    def test_the_keys_of_a_tables_dict_are_the_tables(self):
        backend = _openbess(tables={"containers": "Reference containers"})
        assert backend.tables == {"containers"}

    def test_the_table_lookup_finds_the_backend(self):
        backend = _openbess()
        assert backend_for_table("containers") is backend
        assert backend_for_domain("openbess") is backend
        assert backend_for_table("nope") is None
        assert backend_for_domain("nope") is None

    def test_registered_domains_are_sorted(self):
        register_data_backend(
            "zeta", tables={"z1"}, sqlite_module="zeta_data.DataManager"
        )
        _openbess()
        domains = registered_domains()
        assert isinstance(domains, tuple)
        assert list(domains) == sorted(domains)
        assert {"zeta", "openbess"} <= set(domains)


class TestReRegister:

    def test_registering_the_same_backend_again_changes_nothing(self):
        first = _openbess()
        assert _openbess() is first
        assert backend_for_table("containers") is first

    def test_re_registering_replaces_only_that_domain(self):
        _openbess()
        core = register_data_backend(
            "core-data",
            tables={"countries"},
            sqlite_module="steer_core_data.DataManager",
        )
        new = _openbess(tables={"containers", "rebar_weights"})
        assert backend_for_domain("core-data") is core
        assert backend_for_table("countries") is core
        assert backend_for_table("rebar_weights") is new
        # The tables the domain no longer lists are free again.
        assert backend_for_table("cell_defaults") is None
        register_data_backend(
            "core-data",
            tables={"countries", "cell_defaults"},
            sqlite_module="steer_core_data.DataManager",
        )
        assert backend_for_table("cell_defaults").domain == "core-data"

    def test_a_table_of_another_domain_is_refused(self):
        openbess = _openbess()
        core = register_data_backend(
            "core-data",
            tables={"countries"},
            sqlite_module="steer_core_data.DataManager",
        )
        with pytest.raises(ValueError) as error:
            register_data_backend(
                "core-data",
                tables={"countries", "containers"},
                sqlite_module="steer_core_data.DataManager",
            )
        assert "'containers' (owned by 'openbess')" in str(error.value)
        # Nothing changed.
        assert backend_for_domain("core-data") is core
        assert backend_for_table("containers") is openbess
        assert backend_for_table("countries") is core

    def test_a_new_domain_cannot_take_a_table_either(self):
        _openbess()
        with pytest.raises(ValueError, match="containers"):
            register_data_backend(
                "other", tables={"containers"}, sqlite_module="other_data.DataManager"
            )
        assert "other" not in registered_domains()

    def test_changing_any_field_replaces_the_backend(self):
        first = _openbess()
        second = _openbess(env_var="OTHER_ENV")
        assert second is not first
        assert backend_for_domain("openbess").env_var == "OTHER_ENV"


class TestUnregister:

    def test_it_removes_the_domain_and_frees_its_tables(self):
        backend = _openbess()
        assert unregister_data_backend("openbess") is backend
        assert "openbess" not in registered_domains()
        assert backend_for_table("containers") is None
        register_data_backend(
            "other", tables={"containers"}, sqlite_module="other_data.DataManager"
        )

    def test_an_unknown_domain_is_a_no_op(self):
        assert unregister_data_backend("never-registered") is None


class TestValidation:

    @pytest.mark.parametrize("domain", ["", "open bess", "a/b", "../x", 7, None])
    def test_a_bad_domain(self, domain):
        with pytest.raises(ValueError, match="domain"):
            register_data_backend(domain, tables=set(), sqlite_module="x.DataManager")

    def test_tables_must_not_be_one_string(self):
        with pytest.raises(TypeError, match="single string"):
            register_data_backend(
                "d", tables="containers", sqlite_module="x.DataManager"
            )

    @pytest.mark.parametrize("table", ["", "a b", "a/b", "..", ".hidden", 3])
    def test_a_bad_table_name(self, table):
        with pytest.raises(ValueError, match="table name"):
            register_data_backend("d", tables={table}, sqlite_module="x.DataManager")

    def test_a_route_for_a_table_the_domain_does_not_own(self):
        with pytest.raises(ValueError, match="does not own"):
            register_data_backend(
                "d", tables={"a"}, routes={"b": "d"}, sqlite_module="x.DataManager"
            )

    @pytest.mark.parametrize("route", ["", "/d", "d/", "d//e", "d?x=1", "d e", None])
    def test_a_bad_route(self, route):
        with pytest.raises(ValueError, match="route"):
            register_data_backend(
                "d", tables={"a"}, routes={"a": route}, sqlite_module="x.DataManager"
            )

    @pytest.mark.parametrize("module", ["", "a..b", "a.b.", "1a.b", "a-b.c", None])
    def test_a_bad_sqlite_module(self, module):
        with pytest.raises(ValueError, match="sqlite_module"):
            register_data_backend("d", tables={"a"}, sqlite_module=module)

    def test_a_bad_sqlite_lookup(self):
        with pytest.raises(ValueError, match="sqlite_lookup"):
            register_data_backend(
                "d", tables={"a"}, sqlite_module="x.DataManager", sqlite_lookup="sql"
            )

    @pytest.mark.parametrize("env_var", ["", "A-B", "1ABC", "A B"])
    def test_a_bad_env_var(self, env_var):
        with pytest.raises(ValueError, match="env_var"):
            register_data_backend(
                "d", tables={"a"}, sqlite_module="x.DataManager", env_var=env_var
            )

    def test_a_failed_registration_registers_nothing(self):
        with pytest.raises(ValueError):
            register_data_backend("d", tables={"a"}, sqlite_module="")
        assert "d" not in registered_domains()
        assert backend_for_table("a") is None


class TestDataBackend:

    def test_it_is_frozen(self):
        backend = _openbess()
        with pytest.raises(dataclasses.FrozenInstanceError):
            backend.domain = "other"
        with pytest.raises(TypeError):
            backend.routes["containers"] = "elsewhere"

    def test_it_is_hashable_and_compares_by_value(self):
        a = DataBackend("d", {"x"}, {}, "d_data.DataManager")
        b = DataBackend("d", frozenset({"x"}), {"x": "d"}, "d_data.DataManager")
        assert a == b
        assert hash(a) == hash(b)
        assert a != DataBackend("d", {"x"}, {"x": "e"}, "d_data.DataManager")

    def test_it_pickles_and_copies(self):
        backend = _openbess(routes={"containers": "openbess/equipment"})
        for clone in (pickle.loads(pickle.dumps(backend)), copy.deepcopy(backend)):
            assert clone == backend
            assert clone.routes["containers"] == "openbess/equipment"


class TestThreadSafety:

    def test_concurrent_registrations_of_one_table_leave_one_owner(self):
        barrier = threading.Barrier(16)

        def claim(i):
            barrier.wait()
            try:
                register_data_backend(
                    f"domain-{i}",
                    tables={"contested", f"own-{i}"},
                    sqlite_module="x.DataManager",
                )
                return f"domain-{i}"
            except ValueError:
                return None

        with ThreadPoolExecutor(16) as pool:
            winners = [w for w in pool.map(claim, range(16)) if w is not None]

        assert len(winners) == 1
        assert backend_for_table("contested").domain == winners[0]
        assert (
            backend_for_table(f"own-{winners[0][len('domain-'):]}").domain == winners[0]
        )

    def test_concurrent_idempotent_registrations(self):
        def register(_):
            for _ in range(200):
                _openbess()
            return backend_for_domain("openbess")

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(register, range(8)))
        assert all(result == results[0] for result in results)
        assert backend_for_table("containers").domain == "openbess"


class TestIsDevelopment:

    def test_no_domain_reads_opencell_env(self, monkeypatch):
        monkeypatch.delenv("OPENCELL_ENV", raising=False)
        assert is_development() is True
        monkeypatch.setenv("OPENCELL_ENV", "production")
        assert is_development() is False
        monkeypatch.setenv("OPENCELL_ENV", "DEVELOPMENT")
        assert is_development() is True

    def test_an_empty_opencell_env_is_production_as_before(self, monkeypatch):
        monkeypatch.setenv("OPENCELL_ENV", "")
        assert is_development() is False

    def test_a_domain_variable_that_is_set_decides(self, monkeypatch):
        _openbess()
        monkeypatch.setenv("OPENCELL_ENV", "development")
        monkeypatch.setenv("OPENBESS_ENV", "production")
        assert is_development("openbess") is False
        assert is_development() is True
        monkeypatch.setenv("OPENCELL_ENV", "production")
        monkeypatch.setenv("OPENBESS_ENV", " Development ")
        assert is_development("openbess") is True
        assert is_development() is False

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_an_unset_or_blank_domain_variable_falls_back(self, monkeypatch, value):
        _openbess()
        if value is None:
            monkeypatch.delenv("OPENBESS_ENV", raising=False)
        else:
            monkeypatch.setenv("OPENBESS_ENV", value)
        monkeypatch.setenv("OPENCELL_ENV", "production")
        assert is_development("openbess") is False
        monkeypatch.delenv("OPENCELL_ENV")
        assert is_development("openbess") is True

    def test_a_domain_without_a_variable_reads_opencell_env(self, monkeypatch):
        register_data_backend(
            "plain", tables={"p"}, sqlite_module="plain_data.DataManager"
        )
        monkeypatch.setenv("OPENCELL_ENV", "production")
        assert is_development("plain") is False
        assert is_development("unregistered") is False
        monkeypatch.setenv("OPENCELL_ENV", "development")
        assert is_development("plain") is True
        assert is_development("unregistered") is True


class TestExports:

    def test_the_package_exports_the_api(self):
        for name in (
            "DataBackend",
            "register_data_backend",
            "unregister_data_backend",
            "backend_for_table",
            "backend_for_domain",
            "registered_domains",
            "is_development",
            "use_client",
            "current_client",
            "RevisionTracker",
            "DataManager",
        ):
            assert name in Data.__all__
            assert hasattr(Data, name)

    def test_the_error_classes_are_re_exported(self):
        import importlib

        module = importlib.import_module("steer_core.Data.DataManager")
        for name in (
            "DataManagerError",
            "APIError",
            "AuthenticationError",
            "ForbiddenError",
            "NotFoundError",
            "ConflictError",
        ):
            assert getattr(Data, name) is getattr(module, name)

    def test_data_manager_is_still_the_class(self):
        import importlib

        module = importlib.import_module("steer_core.Data.DataManager")
        assert Data.DataManager is module.DataManager


class TestClientSeam:

    def test_nothing_is_bound_by_default(self):
        assert current_client() is None

    def test_use_client_binds_and_restores(self):
        outer, inner = object(), object()
        with use_client(outer) as bound:
            assert bound is outer
            assert current_client() is outer
            with use_client(inner):
                assert current_client() is inner
            with use_client(None):
                assert current_client() is None
            assert current_client() is outer
        assert current_client() is None

    def test_it_restores_on_error(self):
        with pytest.raises(RuntimeError):
            with use_client(object()):
                raise RuntimeError("boom")
        assert current_client() is None

    def test_a_binding_is_private_to_its_thread(self):
        seen = []
        ready, done = threading.Event(), threading.Event()

        def other():
            ready.wait()
            seen.append(current_client())
            done.set()

        thread = threading.Thread(target=other)
        thread.start()
        with use_client(object()):
            ready.set()
            done.wait(5)
        thread.join(5)
        assert seen == [None]

    def test_it_follows_a_copied_context(self):
        import contextvars

        client = object()
        with use_client(client):
            context = contextvars.copy_context()
        assert context.run(current_client) is client
        assert current_client() is None
