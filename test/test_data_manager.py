# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for steer_core.Data.DataManager (mocked HTTP)."""

import os
from unittest.mock import MagicMock

import pandas as pd
import pytest

from steer_core.Data import register_data_backend
from steer_core.Data.DataManager import (
    APIError,
    AuthenticationError,
    ConflictError,
    DataManager,
    DataManagerError,
    ForbiddenError,
    NotFoundError,
)

# Register domain tables for tests (normally done by steer_opencell_design)
_TEST_MATERIAL_TABLES = {
    "anode_materials",
    "cathode_materials",
    "binder_materials",
    "conductive_additive_materials",
    "current_collector_materials",
    "insulation_materials",
    "separator_materials",
    "tape_materials",
    "prismatic_container_materials",
}
_TEST_CELL_TABLES = {"cell_references", "teardowns", "user_designs", "cell_submissions"}
DataManager.register_tables(
    material_tables=_TEST_MATERIAL_TABLES,
    cell_tables=_TEST_CELL_TABLES,
    material_meta_cols=["name", "date", "version", "reference"],
    cell_meta_cols=[
        "name", "form_factor", "internal_construction",
        "date_created", "version", "chemistry", "visibility", "owner_id",
    ],
)


def _register_openbess():
    register_data_backend(
        "openbess",
        tables={"containers"},
        sqlite_module="steer_openbess_data.DataManager",
    )


@pytest.fixture(autouse=True)
def set_api_url(monkeypatch):
    """Ensure API_URL is set for all tests."""
    monkeypatch.setenv("API_URL", "https://api.example.com/production")
    DataManager._token = None


@pytest.fixture
def dm():
    d = DataManager()
    d._session = MagicMock()
    return d


class TestDataManagerInit:

    def test_missing_api_url_raises(self, monkeypatch):
        monkeypatch.delenv("API_URL", raising=False)
        with pytest.raises(DataManagerError, match="API_URL"):
            DataManager()

    def test_default_timeout(self, dm):
        assert dm._timeout == 30

    def test_custom_timeout(self, monkeypatch):
        monkeypatch.setenv("API_TIMEOUT", "60")
        dm = DataManager()
        assert dm._timeout == 60

    def test_jwt_token_set(self, monkeypatch):
        dm = DataManager(jwt_token="test-token")
        assert dm._token == "test-token"
        assert dm._headers()["Authorization"] == "Bearer test-token"

    def test_context_manager(self, dm):
        with dm as d:
            assert d is dm


class TestInstanceToken:
    """The constructor's token lives on the instance, never on the class."""

    def test_the_token_never_reaches_the_class(self):
        DataManager(jwt_token="alice-token")
        assert DataManager.__dict__["_token"] is None

    def test_the_token_never_reaches_another_instance(self):
        alice = DataManager(jwt_token="alice-token")
        bob = DataManager(jwt_token="bob-token")
        anonymous = DataManager()
        assert alice._headers()["Authorization"] == "Bearer alice-token"
        assert bob._headers()["Authorization"] == "Bearer bob-token"
        assert "Authorization" not in anonymous._headers()

    def test_the_token_never_reaches_a_subclass(self):
        class Sub(DataManager):
            pass

        Sub(jwt_token="sub-token")
        assert Sub._token is None
        assert "Authorization" not in Sub()._headers()

    def test_requests_send_the_instance_token(self):
        alice = DataManager(jwt_token="alice-token")
        alice._session = MagicMock()
        alice._session.request.return_value = MagicMock(
            status_code=200, json=MagicMock(return_value={"items": []})
        )
        alice.get_data("cell_references")
        headers = alice._session.request.call_args.kwargs["headers"]
        assert headers == {"Authorization": "Bearer alice-token"}

    def test_a_new_instance_without_a_token_honours_the_legacy_class_token(self):
        DataManager.set_token("legacy-token")
        try:
            assert DataManager()._headers()["Authorization"] == "Bearer legacy-token"
        finally:
            DataManager.set_token(None)

    def test_the_instance_token_shadows_the_legacy_class_token(self):
        DataManager.set_token("legacy-token")
        try:
            dm = DataManager(jwt_token="mine")
            assert dm._headers()["Authorization"] == "Bearer mine"
        finally:
            DataManager.set_token(None)

    def test_an_instance_can_still_be_shadowed_by_assignment(self, dm):
        # The apps' per-request pattern since 0.2.x.
        dm._token = "per-request"
        assert dm._headers()["Authorization"] == "Bearer per-request"
        assert DataManager._token is None
        dm._token = None
        assert "Authorization" not in dm._headers()


class TestTokenManagement:

    def test_set_token(self):
        DataManager.set_token("my-token")
        assert DataManager._token == "my-token"
        DataManager.set_token(None)
        assert DataManager._token is None

    def test_headers_with_token(self, dm):
        DataManager.set_token("bearer-token")
        headers = dm._headers()
        assert headers["Authorization"] == "Bearer bearer-token"

    def test_headers_no_token(self, dm):
        headers = dm._headers()
        assert "Authorization" not in headers

    def test_headers_auth_required_no_token_raises(self, dm):
        with pytest.raises(AuthenticationError):
            dm._headers(auth_required=True)


class TestClassifyTable:

    def test_material_table(self):
        assert DataManager._classify_table("anode_materials") == "materials"

    def test_cell_table(self):
        assert DataManager._classify_table("cell_references") == "cells"

    def test_unknown_table_raises(self):
        with pytest.raises(ValueError):
            DataManager._classify_table("unknown_table")

    def test_unknown_table_message_is_unchanged(self):
        with pytest.raises(ValueError) as error:
            DataManager._classify_table("unknown_table")
        assert str(error.value) == (
            "Unknown table: 'unknown_table'. "
            "Call DataManager.register_tables() first to register domain tables."
        )

    def test_a_domain_table_routes_under_its_domain(self, isolated_registry):
        _register_openbess()
        assert DataManager._classify_table("containers") == "openbess"

    def test_a_domain_table_can_have_its_own_route(self, isolated_registry):
        register_data_backend(
            "core-data",
            tables={"countries", "fx_rates"},
            routes={"fx_rates": "core-data/finance"},
            sqlite_module="steer_core_data.DataManager",
        )
        assert DataManager._classify_table("countries") == "core-data"
        assert DataManager._classify_table("fx_rates") == "core-data/finance"

    def test_class_sets_assigned_directly_still_route(self, isolated_registry):
        class Legacy(DataManager):
            _material_tables = {"legacy_materials"}
            _cell_tables = {"legacy_cells"}

        assert Legacy._classify_table("legacy_materials") == "materials"
        assert Legacy._classify_table("legacy_cells") == "cells"

    def test_the_registry_wins_over_a_subclass_s_own_sets(self, isolated_registry):
        # 0.2.27 routed by the class's own sets; the registry is process-wide now.
        DataManager.register_tables({"cathode_materials"}, {"cell_references"})

        class Own(DataManager):
            _material_tables = {"cell_references"}
            _cell_tables = {"cathode_materials"}

        assert Own._classify_table("cathode_materials") == "materials"
        assert Own._classify_table("cell_references") == "cells"


class TestRegisterTables:
    """register_tables registers the opencell domain, additively and idempotently."""

    def test_it_registers_the_opencell_domain(self, isolated_registry):
        DataManager.register_tables({"cathode_materials"}, {"cell_references"})
        backend = isolated_registry.backend_for_domain("opencell")
        assert backend.tables == {"cathode_materials", "cell_references"}
        assert dict(backend.routes) == {
            "cathode_materials": "materials",
            "cell_references": "cells",
        }
        assert backend.sqlite_module == "steer_opencell_data.DataManager"
        assert backend.sqlite_lookup == "condition"
        assert backend.env_var is None

    def test_it_keeps_the_class_level_sets_in_sync(self, isolated_registry):
        materials, cells = {"cathode_materials"}, {"cell_references"}
        DataManager.register_tables(materials, cells, ["name"], ["name", "chemistry"])
        assert DataManager._material_tables is materials
        assert DataManager._cell_tables is cells
        assert DataManager._material_meta_cols == ["name"]
        assert DataManager._cell_meta_cols == ["name", "chemistry"]

    def test_omitted_meta_cols_are_kept(self, isolated_registry):
        DataManager.register_tables(set(), set(), ["a"], ["b"])
        DataManager.register_tables({"anode_materials"}, set())
        assert DataManager._material_meta_cols == ["a"]
        assert DataManager._cell_meta_cols == ["b"]

    def test_calling_it_again_changes_nothing(self, isolated_registry):
        DataManager.register_tables(_TEST_MATERIAL_TABLES, _TEST_CELL_TABLES)
        first = isolated_registry.backend_for_domain("opencell")
        for _ in range(3):
            DataManager.register_tables(_TEST_MATERIAL_TABLES, _TEST_CELL_TABLES)
        assert isolated_registry.backend_for_domain("opencell") is first

    def test_it_never_erases_another_domain(self, isolated_registry):
        _register_openbess()
        DataManager.register_tables({"anode_materials"}, {"teardowns"})
        DataManager.register_tables({"cathode_materials"}, {"cell_references"})
        assert DataManager._classify_table("containers") == "openbess"
        assert "openbess" in isolated_registry.registered_domains()
        # Re-registering replaces opencell's own tables.
        assert isolated_registry.backend_for_table("anode_materials") is None
        assert DataManager._classify_table("cathode_materials") == "materials"

    def test_a_table_in_both_sets_is_a_material_table(self, isolated_registry):
        DataManager.register_tables({"shared"}, {"shared", "cell_references"})
        assert DataManager._classify_table("shared") == "materials"

    def test_a_table_owned_by_another_domain_is_refused(self, isolated_registry):
        _register_openbess()
        before = (DataManager._material_tables, DataManager._cell_tables)
        with pytest.raises(ValueError, match="containers"):
            DataManager.register_tables({"containers"}, set())
        assert (DataManager._material_tables, DataManager._cell_tables) == before
        assert DataManager._classify_table("containers") == "openbess"


class TestParseCondition:

    def test_standard_condition(self):
        field, value = DataManager._parse_condition("name = 'LFP'")
        assert field == "name"
        assert value == "LFP"

    def test_spaces_around_equals(self):
        field, value = DataManager._parse_condition("name='Test Cell'")
        assert field == "name"
        assert value == "Test Cell"

    def test_invalid_condition_raises(self):
        with pytest.raises(ValueError):
            DataManager._parse_condition("invalid condition")


class TestGetTableNames:

    def test_returns_sorted_list(self, dm):
        names = dm.get_table_names()
        assert names == sorted(_TEST_MATERIAL_TABLES | _TEST_CELL_TABLES)
        assert isinstance(names, list)

    def test_includes_every_registered_domain(self, dm, isolated_registry):
        _register_openbess()
        assert dm.get_table_names() == sorted(
            _TEST_MATERIAL_TABLES | _TEST_CELL_TABLES | {"containers"}
        )


def _response(status_code=200, json_data=None, text="", content=b""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    resp.content = content
    return resp


class TestDomainRouting:
    """A registered domain's tables are read under /{domain}/{table}."""

    @pytest.fixture(autouse=True)
    def openbess(self, isolated_registry):
        register_data_backend(
            "openbess",
            tables={"containers", "cell_defaults"},
            sqlite_module="steer_openbess_data.DataManager",
            env_var="OPENBESS_ENV",
        )

    def test_a_listing(self, dm):
        dm._session.request.return_value = _response(
            json_data={"table": "containers", "count": 1, "items": [{"name": "Demo"}]}
        )
        df = dm.get_data("containers")
        method, url = dm._session.request.call_args.args
        assert (method, url) == (
            "GET",
            "https://api.example.com/production/openbess/containers",
        )
        assert list(df["name"]) == ["Demo"]

    def test_unique_values(self, dm):
        dm._session.request.return_value = _response(
            json_data={"items": [{"name": "A"}, {"name": "B"}, {"name": "A"}]}
        )
        assert dm.get_unique_values("cell_defaults", "name") == ["A", "B"]
        assert dm._session.request.call_args.args[1].endswith("/openbess/cell_defaults")

    def test_a_condition_returns_every_stored_field(self, dm):
        dm._session.request.return_value = _response(
            json_data={
                "name": "Demo",
                "energy_mwh": 5.0,
                "revision": "0123456789abcdef",
                "download_url": "https://bucket.example.com/x?X-Amz-Signature=s",
                "download_url_expires_in": 3600,
            }
        )
        dm._session.get.return_value = _response(content=b"blob")
        df = dm.get_data("containers", condition="name = 'Demo'")
        assert list(df.columns) == ["name", "object", "energy_mwh", "revision"]
        assert df["object"].iloc[0] == b"blob"
        url = dm._session.request.call_args.args[1]
        assert url.endswith("/openbess/containers/Demo")

    def test_opencell_tables_keep_their_routes(self, dm):
        dm._session.request.return_value = _response(json_data={"items": []})
        dm.get_data("cathode_materials")
        url = dm._session.request.call_args.args[1]
        assert url.endswith("/materials/cathode_materials")
        dm.get_data("teardowns")
        assert dm._session.request.call_args.args[1].endswith("/cells/teardowns")


class TestGetItem:

    def _item(self, **fields):
        return {
            "name": "NMC811",
            "version": 2,
            "revision": "0123456789abcdef",
            "download_url": "https://bucket.example.com/key?X-Amz-Signature=secret",
            "download_url_expires_in": 3600,
            **fields,
        }

    def test_it_returns_the_fields_and_the_object(self, dm):
        dm._session.request.return_value = _response(json_data=self._item())
        dm._session.get.return_value = _response(content=b"serialized")
        item = dm.get_item("cathode_materials", "NMC811")
        assert item == {
            "name": "NMC811",
            "version": 2,
            "revision": "0123456789abcdef",
            "object": b"serialized",
        }
        method, url = dm._session.request.call_args.args
        assert (method, url) == (
            "GET",
            "https://api.example.com/production/materials/cathode_materials/NMC811",
        )
        dm._session.get.assert_called_once_with(
            "https://bucket.example.com/key?X-Amz-Signature=secret", timeout=30
        )

    def test_a_name_with_quotes_is_encoded_not_parsed(self, dm):
        item = self._item(name="O'Brien NMC")
        dm._session.request.return_value = _response(json_data=item)
        dm._session.get.return_value = _response(content=b"x")
        assert dm.get_item("cell_references", "O'Brien NMC")["name"] == "O'Brien NMC"
        url = dm._session.request.call_args.args[1]
        assert url.endswith("/cells/cell_references/O%2527Brien%2520NMC")

    def test_a_404_raises_not_found(self, dm):
        dm._session.request.return_value = _response(404, {"error": "Item not found"})
        with pytest.raises(NotFoundError, match="Item not found"):
            dm.get_item("cathode_materials", "Nope")
        dm._session.get.assert_not_called()

    def test_no_download_url_raises_api_error(self, dm):
        dm._session.request.return_value = _response(json_data={"name": "NMC811"})
        with pytest.raises(APIError, match="No download_url"):
            dm.get_item("cathode_materials", "NMC811")

    def test_it_sends_the_instance_token(self):
        alice = DataManager(jwt_token="alice-token")
        alice._session = MagicMock()
        alice._session.request.return_value = _response(json_data=self._item())
        alice._session.get.return_value = _response(content=b"x")
        alice.get_item("user_designs", "Mine")
        headers = alice._session.request.call_args.kwargs["headers"]
        assert headers == {"Authorization": "Bearer alice-token"}
        # The presigned download never carries the token.
        assert "headers" not in alice._session.get.call_args.kwargs

    def test_an_unknown_table_raises(self, dm):
        with pytest.raises(ValueError, match="Unknown table"):
            dm.get_item("unknown_table", "X")
        dm._session.request.assert_not_called()


class TestRevisions:

    _ANSWER = {
        "revisions": {
            "opencell": {
                "cathode_materials": {
                    "revision": "aaaaaaaaaaaaaaaa",
                    "items": {"NMC811": "bbbbbbbbbbbbbbbb"},
                }
            },
            "openbess": {},
        }
    }

    def test_it_returns_the_revisions_mapping(self, dm):
        dm._session.request.return_value = _response(json_data=self._ANSWER)
        assert dm.revisions() == self._ANSWER["revisions"]
        method, url = dm._session.request.call_args.args
        assert (method, url) == ("GET", "https://api.example.com/production/revisions")

    def test_it_is_anonymous_even_with_tokens(self):
        DataManager.set_token("legacy-token")
        try:
            alice = DataManager(jwt_token="alice-token")
            alice._session = MagicMock()
            alice._session.request.return_value = _response(json_data=self._ANSWER)
            alice.revisions()
        finally:
            DataManager.set_token(None)
        assert alice._session.request.call_args.kwargs["headers"] == {}

    @pytest.mark.parametrize("answer", [{}, {"revisions": None}, {"revisions": []}, []])
    def test_an_answer_without_the_mapping_raises(self, dm, answer):
        dm._session.request.return_value = _response(json_data=answer)
        with pytest.raises(APIError, match="revisions"):
            dm.revisions()

    def test_errors_are_mapped_as_for_any_request(self, dm):
        dm._session.request.return_value = _response(500, text="boom")
        with pytest.raises(APIError, match="HTTP 500"):
            dm.revisions()

    def test_it_has_its_own_timeout(self, monkeypatch):
        monkeypatch.setenv("API_TIMEOUT", "60")
        dm = DataManager()
        dm._session = MagicMock()
        dm._session.request.return_value = _response(json_data=self._ANSWER)

        def sent_timeout():
            return dm._session.request.call_args.kwargs["timeout"]

        dm.revisions()
        assert sent_timeout() == 5.0
        dm.revisions(timeout=1.5)
        assert sent_timeout() == 1.5
        dm.revisions(timeout=None)
        assert sent_timeout() == 60
        dm._session.request.return_value = _response(json_data={"items": []})
        dm.get_data("cathode_materials")
        assert sent_timeout() == 60  # every other request keeps API_TIMEOUT


class TestRequestErrorHandling:

    def _mock_response(self, status_code, json_data=None, text=""):
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = text
        resp.json.return_value = json_data or {}
        resp.content = b""
        return resp

    def test_401_raises_auth_error(self, dm):
        dm._session.request.return_value = self._mock_response(401)
        with pytest.raises(AuthenticationError):
            dm._request("GET", "/test")

    def test_403_raises_forbidden(self, dm):
        dm._session.request.return_value = self._mock_response(403, {"error": "nope"})
        with pytest.raises(ForbiddenError):
            dm._request("GET", "/test")

    def test_404_raises_not_found(self, dm):
        dm._session.request.return_value = self._mock_response(404, {"error": "gone"})
        with pytest.raises(NotFoundError):
            dm._request("GET", "/test")

    def test_409_raises_conflict(self, dm):
        dm._session.request.return_value = self._mock_response(409, {"error": "dup"})
        with pytest.raises(ConflictError):
            dm._request("GET", "/test")

    def test_500_raises_api_error(self, dm):
        dm._session.request.return_value = self._mock_response(500, text="Internal error")
        with pytest.raises(APIError):
            dm._request("GET", "/test")

    def test_204_returns_none(self, dm):
        dm._session.request.return_value = self._mock_response(204)
        assert dm._request("DELETE", "/test") is None


class TestIsDevelopment:

    def test_development_by_default(self, monkeypatch):
        monkeypatch.delenv("OPENCELL_ENV", raising=False)
        from steer_core.Data import is_development
        assert is_development() is True

    def test_production_mode(self, monkeypatch):
        monkeypatch.setenv("OPENCELL_ENV", "production")
        from steer_core.Data import is_development
        assert is_development() is False

    def test_development_mode(self, monkeypatch):
        monkeypatch.setenv("OPENCELL_ENV", "development")
        from steer_core.Data import is_development
        assert is_development() is True

    def test_case_insensitive(self, monkeypatch):
        monkeypatch.setenv("OPENCELL_ENV", "Development")
        from steer_core.Data import is_development
        assert is_development() is True
