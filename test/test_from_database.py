# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for SerializerMixin.from_database across data backends (no network).

The local managers below are real in-memory SQLite databases that read the way the
data packages do: steer_opencell_data takes ``condition=`` (SQL text), the
openbess/core-data managers take ``where=`` (bound parameters).
"""

import sqlite3
import sys
import types

import pandas as pd
import pytest

from steer_core.Data import register_data_backend, use_client
from steer_core.Data.DataManager import DataManager, NotFoundError
from steer_core.Mixins.Serializer import SerializerMixin, allow_class_roots

allow_class_roots(__name__.split(".", 1)[0])


class Widget(SerializerMixin):
    _table_name = ["widgets_a", "widgets_b"]

    def __init__(self, name="w", size=1.0):
        self._name = name
        self._size = size

    @property
    def name(self):
        return self._name

    @property
    def size(self):
        return self._size


def _blob(name, size=1.0):
    return Widget(name, size).serialize()


class _SQLiteManager:
    """An in-memory SQLite database holding ``ROWS`` ({table: [names]})."""

    ROWS: dict = {}
    instances: list = []

    def __init__(self):
        self._connection = sqlite3.connect(":memory:")
        self.calls = []
        self.closed = False
        for table, names in self.ROWS.items():
            self._connection.execute(f"CREATE TABLE {table} (name TEXT, object BLOB)")
            for i, name in enumerate(names):
                self._connection.execute(
                    f"INSERT INTO {table} VALUES (?, ?)", (name, _blob(name, float(i)))
                )
        type(self).instances.append(self)

    def get_unique_values(self, table_name, column_name):
        self.calls.append(("get_unique_values", table_name))
        cursor = self._connection.execute(
            f"SELECT DISTINCT {column_name} FROM {table_name}"
        )
        return [row[0] for row in cursor.fetchall()]


class ConditionManager(_SQLiteManager):
    """Reads like steer_opencell_data.DataManager: the condition is SQL text."""

    def get_data(self, table_name, columns=None, condition=None, latest_column=None):
        self.calls.append(("get_data", table_name, condition))
        query = f"SELECT name, object FROM {table_name}"
        if condition:
            query += f" WHERE {condition}"
        rows = self._connection.execute(query).fetchall()
        return pd.DataFrame(rows, columns=["name", "object"])

    def close(self):
        # As steer_opencell_data's: it commits first, so a second close() on the
        # same connection raises, and __del__ calls it again.
        if hasattr(self, "_connection") and self._connection:
            self._connection.commit()
            self._connection.close()
            self.closed = True

    def __del__(self):
        self.close()


class WhereManager(_SQLiteManager):
    """Reads like steer_openbess_data.DataManager: where= values are bound."""

    def get_data(self, table_name, columns=None, where=None, latest_column=None):
        self.calls.append(("get_data", table_name, where))
        clauses = " AND ".join(f"{column} = ?" for column in (where or {}))
        query = f"SELECT name, object FROM {table_name}"
        if clauses:
            query += f" WHERE {clauses}"
        rows = self._connection.execute(query, list((where or {}).values())).fetchall()
        return pd.DataFrame(rows, columns=["name", "object"])

    def close(self):
        self._connection.close()
        self.closed = True


def _install(monkeypatch, module_path, manager_class, rows):
    manager_class = type(
        manager_class.__name__, (manager_class,), {"ROWS": rows, "instances": []}
    )
    module = types.ModuleType(module_path)
    module.DataManager = manager_class
    monkeypatch.setitem(sys.modules, module_path, module)
    return manager_class


@pytest.fixture(autouse=True)
def _environment(monkeypatch, isolated_registry):
    monkeypatch.delenv("OPENCELL_ENV", raising=False)
    monkeypatch.delenv("FAKEBESS_ENV", raising=False)
    monkeypatch.setenv("API_URL", "https://api.example.com/production")
    DataManager._token = None


@pytest.fixture
def opencell_data(monkeypatch):
    """A fake steer_opencell_data.DataManager (condition= lookups)."""
    return _install(
        monkeypatch,
        "steer_opencell_data.DataManager",
        ConditionManager,
        {
            "widgets_a": ["Alpha", "O'Brien NMC", "x' OR name LIKE '%"],
            "widgets_b": ["Beta"],
        },
    )


@pytest.fixture
def fakebess(monkeypatch):
    """A registered "where" domain with its own env var, and its local data."""
    register_data_backend(
        "fakebess",
        tables={"containers_x", "racks_x"},
        sqlite_module="fakebess_data.DataManager",
        env_var="FAKEBESS_ENV",
    )
    return _install(
        monkeypatch,
        "fakebess_data.DataManager",
        WhereManager,
        {"containers_x": ["Demo", "Quote's"], "racks_x": ["Rack"]},
    )


class FakeClient:
    """A REST client: get_item / get_unique_values over {table: {name: blob}}."""

    def __init__(self, data, token=None):
        self.data = data
        self._token = token
        self.calls = []

    def get_item(self, table_name, name):
        self.calls.append(("get_item", table_name, name))
        try:
            blob = self.data[table_name][name]
        except KeyError:
            raise NotFoundError(f"{name} not found") from None
        return {"name": name, "revision": "0" * 16, "object": blob}

    def get_unique_values(self, table_name, column_name):
        self.calls.append(("get_unique_values", table_name))
        return list(self.data.get(table_name, {}))


# -- Development: OpenCell's condition= SQLite manager ------------------------


class TestDevelopmentCondition:

    def test_an_unregistered_table_reads_opencell_data(self, opencell_data):
        widget = Widget.from_database("Beta")
        assert widget.name == "Beta"
        [manager] = opencell_data.instances
        assert ("get_data", "widgets_b", "name = 'Beta'") in manager.calls

    def test_a_quoted_name_is_escaped(self, opencell_data):
        widget = Widget.from_database("O'Brien NMC")
        assert widget.name == "O'Brien NMC"
        [manager] = opencell_data.instances
        assert ("get_data", "widgets_a", "name = 'O''Brien NMC'") in manager.calls

    def test_a_name_that_looks_like_sql_is_only_a_name(self, opencell_data):
        widget = Widget.from_database("x' OR name LIKE '%")
        assert widget.name == "x' OR name LIKE '%"
        assert widget.size == 2.0  # the third row, not the first

    def test_the_registered_opencell_domain_reads_the_same_way(self, opencell_data):
        DataManager.register_tables({"widgets_a"}, {"widgets_b"})
        assert Widget.from_database("O'Brien NMC").name == "O'Brien NMC"

    def test_the_manager_is_closed_and_its_connection_dropped(self, opencell_data):
        Widget.from_database("Alpha")
        [manager] = opencell_data.instances
        assert manager.closed
        assert manager._connection is None

    def test_its_del_never_closes_twice(self, opencell_data, monkeypatch):
        import gc

        unraisable = []
        monkeypatch.setattr(sys, "unraisablehook", unraisable.append)
        Widget.from_database("Alpha")
        opencell_data.instances.clear()
        gc.collect()
        assert unraisable == []

    def test_the_fake_close_is_not_idempotent(self, opencell_data):
        # Guards the test above: closing the same connection twice raises.
        manager = opencell_data()
        connection = manager._connection
        manager.close()
        manager._connection = connection
        with pytest.raises(sqlite3.ProgrammingError):
            manager.close()
        manager._connection = None

    def test_one_manager_serves_every_table_of_a_call(self, opencell_data):
        Widget.from_database("Beta")  # misses widgets_a, then finds widgets_b
        assert len(opencell_data.instances) == 1

    def test_a_miss_keeps_the_error_text(self, opencell_data):
        with pytest.raises(ValueError) as error:
            Widget.from_database("Nope")
        assert str(error.value) == (
            "'Nope' not found in tables ['widgets_a', 'widgets_b']. "
            "Available: ['Alpha', \"O'Brien NMC\", \"x' OR name LIKE '%\", 'Beta']"
        )
        assert opencell_data.instances[0].closed

    def test_the_import_error_hint_is_unchanged(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "steer_opencell_data.DataManager", None)
        with pytest.raises(ImportError) as error:
            Widget.from_database("Alpha")
        assert str(error.value).startswith(
            "Development mode (OPENCELL_ENV=development, the default) requires the "
            "'steer-opencell-data' package"
        )
        assert "OPENCELL_ENV=production and API_URL" in str(error.value)

    def test_a_class_without_tables(self):
        class Bare(SerializerMixin):
            pass

        with pytest.raises(NotImplementedError, match="_table_name"):
            Bare.from_database("x")


# -- Development: a "where" backend ------------------------------------------


class TestDevelopmentWhere:

    def test_it_binds_the_name(self, fakebess):
        widget = Widget.from_database("Quote's", table_name="containers_x")
        assert widget.name == "Quote's"
        [manager] = fakebess.instances
        assert manager.calls == [("get_data", "containers_x", {"name": "Quote's"})]
        assert manager.closed

    def test_it_tries_the_next_table(self, fakebess):
        class Equipment(Widget):
            _table_name = ["containers_x", "racks_x"]

        assert Equipment.from_database("Rack").name == "Rack"
        [manager] = fakebess.instances
        assert [call[:2] for call in manager.calls] == [
            ("get_data", "containers_x"),
            ("get_data", "racks_x"),
        ]

    def test_a_miss_keeps_the_error_text(self, fakebess):
        with pytest.raises(ValueError) as error:
            Widget.from_database("Nope", table_name="containers_x")
        assert str(error.value) == (
            "'Nope' not found in tables ['containers_x']. "
            "Available: ['Demo', \"Quote's\"]"
        )

    def test_the_import_error_names_the_module(self, monkeypatch):
        register_data_backend(
            "fakebess",
            tables={"containers_x"},
            sqlite_module="fakebess_data.DataManager",
            env_var="FAKEBESS_ENV",
        )
        monkeypatch.setitem(sys.modules, "fakebess_data.DataManager", None)
        with pytest.raises(ImportError) as error:
            Widget.from_database("Demo", table_name="containers_x")
        message = str(error.value)
        assert "'fakebess-data' package ('fakebess_data.DataManager')" in message
        assert "'fakebess' tables" in message
        assert "OPENCELL_ENV=development, the default" in message
        monkeypatch.setenv("FAKEBESS_ENV", "development")
        with pytest.raises(ImportError, match="FAKEBESS_ENV=production"):
            Widget.from_database("Demo", table_name="containers_x")

    def test_a_module_without_a_data_manager(self, monkeypatch):
        register_data_backend(
            "fakebess",
            tables={"containers_x"},
            sqlite_module="fakebess_data.DataManager",
        )
        monkeypatch.setitem(
            sys.modules,
            "fakebess_data.DataManager",
            types.ModuleType("fakebess_data.DataManager"),
        )
        with pytest.raises(ImportError, match="no DataManager class"):
            Widget.from_database("Demo", table_name="containers_x")

    def test_a_manager_without_close_is_fine(self, monkeypatch):
        register_data_backend(
            "fakebess",
            tables={"containers_x"},
            sqlite_module="fakebess_data.DataManager",
        )
        manager_class = _install(
            monkeypatch,
            "fakebess_data.DataManager",
            WhereManager,
            {"containers_x": ["Demo"]},
        )
        manager_class.close = None
        assert Widget.from_database("Demo", table_name="containers_x").name == "Demo"


# -- Modes per domain -------------------------------------------------------


class TestModesPerDomain:

    def test_a_domain_variable_sends_only_its_tables_to_the_api(
        self, monkeypatch, opencell_data, fakebess
    ):
        monkeypatch.setenv(
            "FAKEBESS_ENV", "production"
        )  # OPENCELL_ENV unset: development
        client = FakeClient({"containers_x": {"Demo": _blob("Demo")}})

        class Mixed(Widget):
            _table_name = ["widgets_a", "containers_x"]

        assert Mixed.from_database("Demo", client=client).name == "Demo"
        assert Mixed.from_database("Alpha", client=client).name == "Alpha"
        assert client.calls == [("get_item", "containers_x", "Demo")]
        assert fakebess.instances == []  # the fakebess SQLite was never opened

    def test_opencell_production_does_not_move_a_domain_in_development(
        self, monkeypatch, fakebess
    ):
        monkeypatch.setenv("OPENCELL_ENV", "production")
        monkeypatch.setenv("FAKEBESS_ENV", "development")
        client = FakeClient({})
        assert (
            Widget.from_database("Demo", table_name="containers_x", client=client).name
            == "Demo"
        )
        assert client.calls == []


# -- Production ---------------------------------------------------------------


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("OPENCELL_ENV", "production")


class TestProduction:

    def test_the_client_argument_is_used(self, production):
        client = FakeClient({"widgets_a": {"Alpha": _blob("Alpha")}})
        assert Widget.from_database("Alpha", client=client).name == "Alpha"
        assert client.calls == [("get_item", "widgets_a", "Alpha")]

    def test_a_404_tries_the_next_table(self, production):
        client = FakeClient({"widgets_b": {"Beta": _blob("Beta")}})
        assert Widget.from_database("Beta", client=client).name == "Beta"
        assert client.calls == [
            ("get_item", "widgets_a", "Beta"),
            ("get_item", "widgets_b", "Beta"),
        ]

    def test_a_quoted_name_reaches_the_client_as_it_is(self, production):
        client = FakeClient({"widgets_a": {"O'Brien NMC": _blob("O'Brien NMC")}})
        assert Widget.from_database("O'Brien NMC", client=client).name == "O'Brien NMC"
        assert client.calls == [("get_item", "widgets_a", "O'Brien NMC")]

    def test_a_non_string_name_is_looked_up_as_text(self, production):
        # 0.2.27 put the name in "name = '{name}'", so 123 meant the item "123".
        client = FakeClient({"widgets_b": {"123": _blob("123")}})
        assert Widget.from_database(123, client=client).name == "123"
        assert client.calls == [
            ("get_item", "widgets_a", "123"),
            ("get_item", "widgets_b", "123"),
        ]

    def test_a_non_string_name_reaches_the_api_as_text(self, production):
        from unittest.mock import MagicMock

        DataManager.register_tables({"widgets_a"}, {"widgets_b"})
        client = DataManager()
        client._session = MagicMock()
        client._session.request.return_value = MagicMock(
            status_code=200,
            json=MagicMock(
                return_value={"name": "123", "download_url": "https://s3.example.com/x"}
            ),
        )
        client._session.get.return_value = MagicMock(content=_blob("123"))
        assert Widget.from_database(123, client=client).name == "123"
        url = client._session.request.call_args.args[1]
        assert url == "https://api.example.com/production/materials/widgets_a/123"

    def test_a_miss_keeps_the_error_text(self, production):
        client = FakeClient({"widgets_a": {"Alpha": b""}, "widgets_b": {"Beta": b""}})
        with pytest.raises(ValueError) as error:
            Widget.from_database("Nope", client=client)
        assert str(error.value) == (
            "'Nope' not found in tables ['widgets_a', 'widgets_b']. "
            "Available: ['Alpha', 'Beta']"
        )

    def test_a_bound_client_is_used(self, production):
        client = FakeClient({"widgets_a": {"Alpha": _blob("Alpha")}})
        with use_client(client):
            assert Widget.from_database("Alpha").name == "Alpha"
        assert client.calls == [("get_item", "widgets_a", "Alpha")]

    def test_the_client_argument_wins_over_a_bound_client(self, production):
        bound = FakeClient({})
        given = FakeClient({"widgets_a": {"Alpha": _blob("Alpha")}})
        with use_client(bound):
            Widget.from_database("Alpha", client=given)
        assert bound.calls == []
        assert len(given.calls) == 1

    def test_without_a_client_a_new_anonymous_data_manager_reads(
        self, production, monkeypatch
    ):
        DataManager.register_tables({"widgets_a"}, {"widgets_b"})
        seen = []

        def get_item(self, table_name, name):
            seen.append((type(self), self._token, table_name, name))
            return {"name": name, "object": _blob(name)}

        monkeypatch.setattr(DataManager, "get_item", get_item)
        assert Widget.from_database("Alpha").name == "Alpha"
        assert seen == [(DataManager, None, "widgets_a", "Alpha")]

    def test_the_default_data_manager_honours_a_legacy_class_token(
        self, production, monkeypatch
    ):
        seen = []

        def get_item(self, table_name, name):
            seen.append(self._token)
            return {"name": name, "object": _blob(name)}

        monkeypatch.setattr(DataManager, "get_item", get_item)
        DataManager.set_token("legacy-token")
        Widget.from_database("Alpha")
        assert seen == ["legacy-token"]

    def test_a_per_request_token_never_leaks(self, production, monkeypatch):
        DataManager.register_tables({"widgets_a"}, {"widgets_b"})
        seen = []

        def get_item(self, table_name, name):
            seen.append(self._token)
            return {"name": name, "object": _blob(name)}

        monkeypatch.setattr(DataManager, "get_item", get_item)
        with use_client(DataManager(jwt_token="alice-token")):
            Widget.from_database("Alpha")
        Widget.from_database("Alpha")
        assert seen == ["alice-token", None]
        assert DataManager._token is None

    def test_a_real_data_manager_end_to_end(self, production):
        from unittest.mock import MagicMock

        DataManager.register_tables({"widgets_a"}, {"widgets_b"})
        client = DataManager(jwt_token="alice-token")
        client._session = MagicMock()
        missing = MagicMock(
            status_code=404, json=MagicMock(return_value={"error": "gone"})
        )
        found = MagicMock(
            status_code=200,
            json=MagicMock(
                return_value={
                    "name": "Beta",
                    "download_url": "https://s3.example.com/b",
                }
            ),
        )
        client._session.request.side_effect = [missing, found]
        client._session.get.return_value = MagicMock(content=_blob("Beta"))
        assert Widget.from_database("Beta", client=client).name == "Beta"
        urls = [call.args[1] for call in client._session.request.call_args_list]
        assert urls == [
            "https://api.example.com/production/materials/widgets_a/Beta",
            "https://api.example.com/production/cells/widgets_b/Beta",
        ]

    def test_an_unregistered_table_is_refused_as_before(self, production):
        with pytest.raises(ValueError, match="Unknown table"):
            Widget.from_database("Alpha")

    def test_no_api_url_is_refused_as_before(self, production, monkeypatch):
        from steer_core.Data import DataManagerError

        monkeypatch.delenv("API_URL")
        with pytest.raises(DataManagerError, match="API_URL"):
            Widget.from_database("Alpha")
