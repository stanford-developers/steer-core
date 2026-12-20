# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import logging
import os
import re
import time
import urllib.parse

import pandas as pd
import requests

from .registry import (
    OPENCELL_DOMAIN,
    OPENCELL_SQLITE_MODULE,
    _registered_tables,
    backend_for_table,
    register_data_backend,
)

logger = logging.getLogger("steer_core.DataManager")
logger.setLevel(logging.DEBUG)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("[%(name)s] %(message)s"))
    logger.addHandler(_handler)

class DataManagerError(Exception):
    """Base exception for DataManager errors."""

class APIError(DataManagerError):
    """Unexpected API error (5xx or unrecognised status)."""

class AuthenticationError(DataManagerError):
    """401 — token missing or invalid."""

class ForbiddenError(DataManagerError):
    """403 — insufficient permissions."""

class NotFoundError(DataManagerError):
    """404 — resource does not exist."""

class ConflictError(DataManagerError):
    """409 — name already taken."""

# Response fields that describe the transfer, not the stored item.
_TRANSPORT_FIELDS = frozenset({"download_url", "download_url_expires_in"})

class DataManager:
    """Generic REST client for the STEER data API.

    Provides low-level ``get_data``, ``get_item``, ``insert_data`` and
    ``remove_data`` operations.  Domain-specific convenience methods (material
    getters, cell fork/publish) should live in a subclass (see
    ``steer_opencell_design.Data.OpenCellDataManager``).

    Routing comes from the data-backend registry
    (:mod:`steer_core.Data.registry`): a table is read under
    ``/{route}/{table}``, where the route is its domain's name unless the domain
    gave the table its own.  :meth:`register_tables` registers the ``opencell``
    domain, whose tables keep their ``/materials/…`` and ``/cells/…`` routes;
    other domains register with :func:`steer_core.Data.register_data_backend`.

    Tokens: ``DataManager(jwt_token=token)`` sends ``token`` from that instance
    only, so per-user clients never share credentials.  :meth:`set_token` sets a
    process-wide default that every instance created without a token sends; it
    is kept for scripts and is not for per-user use.
    """

    #: Legacy process-wide default token (see :meth:`set_token`). An instance
    #: created with ``jwt_token`` shadows it with its own ``_token``.
    _token: str | None = None
    _material_tables: set[str] = set()
    _cell_tables: set[str] = set()
    _material_meta_cols: list[str] = []
    _cell_meta_cols: list[str] = []

    @classmethod
    def register_tables(
        cls,
        material_tables: set[str],
        cell_tables: set[str],
        material_meta_cols: list[str] | None = None,
        cell_meta_cols: list[str] | None = None,
    ) -> None:
        """Register OpenCell's table names and metadata columns.

        Registers (or re-registers) the ``opencell`` data backend: material
        tables route to ``/materials/{table}``, cell tables to
        ``/cells/{table}``, and development reads go to
        ``steer_opencell_data.DataManager`` (``condition=`` lookups).  Other
        registered domains are left as they are.  Calling it again with the
        same arguments is cheap and changes nothing, so it is safe to call on
        every import or constructor.

        The class-level sets ``_material_tables`` / ``_cell_tables`` (and the
        metadata column lists) are still assigned, as before 0.2.28.

        Parameters
        ----------
        material_tables : set[str]
            Table names whose API path is ``/materials/{table}``.
        cell_tables : set[str]
            Table names whose API path is ``/cells/{table}``.
        material_meta_cols : list[str], optional
            Columns returned for material listings.
        cell_meta_cols : list[str], optional
            Columns returned for cell listings.

        Raises
        ------
        ValueError
            A table is already registered to another domain.
        """
        routes = {table: "cells" for table in cell_tables}
        # A table in both sets is a material table, as _classify_table always had it.
        routes.update({table: "materials" for table in material_tables})
        register_data_backend(
            OPENCELL_DOMAIN,
            tables=routes.keys(),
            routes=routes,
            sqlite_module=OPENCELL_SQLITE_MODULE,
            sqlite_lookup="condition",
        )
        cls._material_tables = material_tables
        cls._cell_tables = cell_tables
        if material_meta_cols is not None:
            cls._material_meta_cols = material_meta_cols
        if cell_meta_cols is not None:
            cls._cell_meta_cols = cell_meta_cols

    def __init__(self, jwt_token: str | None = None):
        """Create a client for the API at the ``API_URL`` environment variable.

        Parameters
        ----------
        jwt_token : str, optional
            The caller's JWT, sent from this instance only (never stored on the
            class).  Without it, the instance sends the legacy process-wide
            token from :meth:`set_token`, if any, and is anonymous otherwise.

        Raises
        ------
        DataManagerError
            ``API_URL`` is not set.
        """
        self._api_url = os.environ.get("API_URL")
        if not self._api_url:
            raise DataManagerError(
                "API_URL environment variable is required. "
                "Set it to the base URL of the OpenCell REST API "
                "(e.g. https://api.opencell.example.com/production)."
            )
        self._api_url = self._api_url.rstrip("/")
        self._timeout = int(os.environ.get("API_TIMEOUT", "30"))
        self._session = requests.Session()
        if jwt_token:
            self._token = jwt_token

    # -- Context manager (no-op) -------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def close(self) -> None:
        pass

    # -- Token management --------------------------------------------------

    @classmethod
    def set_token(cls, token: str | None) -> None:
        """Set the legacy process-wide default JWT (``None`` clears it).

        Every instance created without ``jwt_token`` sends this token, in every
        thread, so it is only for single-user scripts.  A server must never use
        it for a user's token: create a client per request with
        ``DataManager(jwt_token=token)`` and bind it with
        :func:`steer_core.Data.use_client` instead.
        """
        cls._token = token

    # -- Internal helpers --------------------------------------------------

    def _headers(self, auth_required: bool = False) -> dict:
        headers: dict[str, str] = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        elif auth_required:
            raise AuthenticationError(
                "JWT token required for this operation. "
                "Create the client with DataManager(jwt_token=token)."
            )
        return headers

    @classmethod
    def _classify_table(cls, table_name: str) -> str:
        """Return the URL prefix that serves *table_name*.

        The prefix comes from the data-backend registry: ``'materials'`` or
        ``'cells'`` for OpenCell's tables, the domain's name (e.g.
        ``'openbess'``) for another domain's tables, unless that domain gave
        the table a route of its own.
        """
        backend = backend_for_table(table_name)
        if backend is not None:
            return backend.routes[table_name]
        # Class-level sets assigned directly rather than through register_tables().
        if table_name in cls._material_tables:
            return "materials"
        if table_name in cls._cell_tables:
            return "cells"
        raise ValueError(
            f"Unknown table: {table_name!r}. "
            "Call DataManager.register_tables() first to register domain tables."
        )

    @staticmethod
    def _parse_condition(condition: str) -> tuple[str, str]:
        """Parse ``"name = 'LFP'"`` → ``('name', 'LFP')``.

        This is the only condition format used by ``from_database()``.
        """
        match = re.match(r"(\w+)\s*=\s*'([^']*)'", condition.strip())
        if not match:
            raise ValueError(f"Cannot parse condition: {condition}")
        return match.group(1), match.group(2)

    def _request(self, method: str, path: str, auth_required: bool = False, **kwargs):
        """Make an HTTP request and return parsed JSON (or *None* for 204)."""
        return self._send(method, path, self._headers(auth_required), **kwargs)

    def _send(
        self,
        method: str,
        path: str,
        headers: dict,
        *,
        timeout: float | None = None,
        **kwargs,
    ):
        """Send a request with exactly *headers*; errors map as in :meth:`_request`.

        *timeout* defaults to ``API_TIMEOUT`` (``self._timeout``).
        """
        url = f"{self._api_url}{path}"
        t0 = time.perf_counter()
        resp = self._session.request(
            method,
            url,
            headers=headers,
            timeout=self._timeout if timeout is None else timeout,
            **kwargs,
        )
        elapsed = (time.perf_counter() - t0) * 1000
        logger.info("[API] %s %s -> %d (%d ms)", method, path, resp.status_code, elapsed)
        if resp.status_code == 204:
            return None
        if resp.status_code == 401:
            raise AuthenticationError("Authentication required")
        if resp.status_code == 403:
            msg = "Forbidden"
            try:
                msg = resp.json().get("error", msg)
            except (ValueError, KeyError):
                pass
            raise ForbiddenError(msg)
        if resp.status_code == 404:
            msg = "Not found"
            try:
                msg = resp.json().get("error", msg)
            except (ValueError, KeyError):
                pass
            raise NotFoundError(msg)
        if resp.status_code == 409:
            msg = "Conflict"
            try:
                msg = resp.json().get("error", msg)
            except (ValueError, KeyError):
                pass
            raise ConflictError(msg)
        if resp.status_code >= 400:
            raise APIError(f"HTTP {resp.status_code}: {resp.text}")
        return resp.json()

    def _download_blob(self, download_url: str) -> bytes:
        """Download serialized object bytes from a presigned S3 URL."""
        t0 = time.perf_counter()
        resp = self._session.get(download_url, timeout=self._timeout)
        resp.raise_for_status()
        elapsed = (time.perf_counter() - t0) * 1000
        logger.info("[S3] Downloaded %.1f KB in %d ms", len(resp.content) / 1024, elapsed)
        return resp.content

    @staticmethod
    def _encode(name: str) -> str:
        # Double-encode: API Gateway decodes path parameters once automatically
        single = urllib.parse.quote(name, safe="")
        return urllib.parse.quote(single, safe="")

    # -- Read operations ---------------------------------------------------

    def get_data(
        self,
        table_name: str,
        columns: list[str] | None = None,
        condition: str | list[str] | None = None,
        latest_column: str | None = None,
    ) -> pd.DataFrame:
        """Retrieve data from the API.

        When *condition* is provided (``"name = 'X'"``), fetches a single item
        **including** the serialized object blob.  The ``object`` column
        contains raw ``bytes`` — identical to what SQLite returned.  The
        condition cannot express a name that contains a quote; use
        :meth:`get_item` for one item by name.

        When called **without** a condition, returns metadata-only rows (no
        ``object`` column).

        The table is read under ``/{route}/{table}`` (see
        :meth:`_classify_table`), so a registered domain's table is read under
        ``/{domain}/{table}``.
        """
        resource_type = self._classify_table(table_name)
        auth = resource_type == "cells"

        if condition is not None:
            return self._get_data_with_condition(
                table_name, resource_type, columns, condition, latest_column, auth
            )

        # -- Listing (no condition) ----------------------------------------
        data = self._request("GET", f"/{resource_type}/{table_name}", auth_required=False)
        items = data.get("items", [])
        if not items:
            return pd.DataFrame()

        df = pd.DataFrame(items)

        if latest_column and latest_column in df.columns:
            df = df.sort_values(latest_column, ascending=False).head(1).reset_index(drop=True)

        if columns:
            available = [c for c in columns if c in df.columns]
            df = df[available]

        return df

    def _get_data_with_condition(
        self,
        table_name: str,
        resource_type: str,
        columns: list[str] | None,
        condition: str | list[str],
        latest_column: str | None,
        auth: bool,
    ) -> pd.DataFrame:
        """Handle ``get_data()`` when a condition is supplied."""
        # Normalise condition list to a single dict of field→value
        if isinstance(condition, list):
            parsed = dict(self._parse_condition(c) for c in condition)
        else:
            field, value = self._parse_condition(condition)
            parsed = {field: value}

        name = parsed.get("name")
        if name is None:
            raise ValueError(
                f"Condition must include 'name': {condition}"
            )

        data, blob = self._fetch_item(resource_type, table_name, name)

        # Build a single-row DataFrame matching the SQLite schema
        row: dict = {"name": data["name"], "object": blob}

        if resource_type == "materials":
            row["date"] = data.get("date")
            row["version"] = data.get("version")
            row["reference"] = data.get("reference")
        elif resource_type == "cells":
            row["form_factor"] = data.get("form_factor")
            row["internal_construction"] = data.get("internal_construction")
            row["date_created"] = data.get("date_created")
            row["version"] = data.get("version")
            row["chemistry"] = data.get("chemistry")
        else:
            # Another domain's table: every stored field the API returns.
            for key, value in data.items():
                if key not in row and key not in _TRANSPORT_FIELDS:
                    row[key] = value

        df = pd.DataFrame([row])

        if latest_column and latest_column in df.columns:
            df = df.sort_values(latest_column, ascending=False).head(1).reset_index(drop=True)

        if columns:
            available = [c for c in columns if c in df.columns]
            df = df[available]

        return df

    def _fetch_item(
        self, resource_type: str, table_name: str, name: str
    ) -> tuple[dict, bytes]:
        """GET one item under *resource_type*, then its blob from ``download_url``."""
        data = self._request(
            "GET",
            f"/{resource_type}/{table_name}/{self._encode(name)}",
            auth_required=False,
        )

        # Download the object blob via presigned URL
        download_url = (data or {}).get("download_url")
        if not download_url:
            raise APIError(
                f"No download_url in response for {table_name}/{name}"
            )
        return data, self._download_blob(download_url)

    def get_item(self, table_name: str, name: str) -> dict:
        """Fetch one item by name, with its serialized object.

        GETs ``/{route}/{table_name}/{name}`` (the name is encoded, never parsed,
        so it may hold quotes or any other character), then downloads the blob
        from the presigned ``download_url`` in the answer.  The instance's token
        is sent when it has one, so a per-user client can read that user's
        items.

        Parameters
        ----------
        table_name : str
            A registered table.
        name : str
            The item's name.

        Returns
        -------
        dict
            The item's fields as the API returns them (e.g. ``name``,
            ``version``, ``revision``) plus ``object``: the serialized bytes.
            The transfer fields ``download_url`` and
            ``download_url_expires_in`` are left out.

        Raises
        ------
        NotFoundError
            The API answers 404: no such item, or not visible to this caller.
        ValueError
            *table_name* is not registered.
        APIError
            The answer has no ``download_url``, or another API failure.
        """
        resource_type = self._classify_table(table_name)
        data, blob = self._fetch_item(resource_type, table_name, name)
        item = {k: v for k, v in data.items() if k not in _TRANSPORT_FIELDS}
        item["object"] = blob
        return item

    def revisions(self, timeout: float | None = 5.0) -> dict:
        """Fetch the change markers of the reference data (``GET /revisions``).

        The request is always anonymous: no ``Authorization`` header is sent,
        even when this instance (or the class) has a token.

        Parameters
        ----------
        timeout : float or None, optional
            Seconds to wait for the connection and for each read (as
            ``requests`` applies it).  Defaults to 5, not ``API_TIMEOUT``: a
            caller waits on this fetch inside one of its own requests.
            ``None`` uses ``API_TIMEOUT``.

        Returns
        -------
        dict
            ``{domain: {table: {"revision": str, "items": {name: str}}}}``.
            An item's revision changes whenever any of its stored attributes
            changes; a table's revision changes whenever any of its visible
            items does (or one is added or removed).

        Raises
        ------
        APIError
            The answer holds no ``revisions`` mapping, or another API failure.
        requests.Timeout
            The API did not answer within *timeout*.
        """
        data = self._send("GET", "/revisions", {}, timeout=timeout)
        revisions = data.get("revisions") if isinstance(data, dict) else None
        if not isinstance(revisions, dict):
            raise APIError("GET /revisions did not answer a 'revisions' mapping")
        return revisions

    def get_unique_values(self, table_name: str, column_name: str) -> list:
        """Return unique values for *column_name* from the listing endpoint."""
        resource_type = self._classify_table(table_name)
        data = self._request("GET", f"/{resource_type}/{table_name}", auth_required=False)
        items = data.get("items", [])
        seen: set = set()
        result: list = []
        for item in items:
            val = item.get(column_name)
            if val is not None and val not in seen:
                seen.add(val)
                result.append(val)
        return result

    def get_table_names(self) -> list[str]:
        """Every table this client can read: OpenCell's and each registered domain's."""
        return sorted(
            set(self._material_tables) | set(self._cell_tables) | _registered_tables()
        )

    # -- Write operations --------------------------------------------------

    def insert_data(self, table_name: str, data: pd.DataFrame) -> None:
        """Save a cell to the API.

        Extracts ``name`` and ``object`` (serialized blob) from the DataFrame,
        then uploads via presigned URL.
        """
        if data.empty:
            return

        columns = set(data.columns)
        meta_cols = {"form_factor", "internal_construction", "chemistry", "version"}

        for row in data.to_dict("records"):
            name = row["name"]
            encoded_name = self._encode(name)

            body: dict = {"update_object": True}
            for col in meta_cols & columns:
                if pd.notna(row[col]):
                    body[col] = row[col]

            resp = self._request(
                "PUT",
                f"/cells/{table_name}/{encoded_name}",
                auth_required=True,
                json=body,
            )

            upload_url = resp.get("upload_url")
            if upload_url and "object" in columns and row.get("object") is not None:
                blob = row["object"]
                if isinstance(blob, str):
                    blob = blob.encode("latin-1")
                upload_resp = self._session.put(
                    upload_url,
                    data=blob,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=self._timeout,
                )
                upload_resp.raise_for_status()

    def remove_data(self, table_name: str, condition: str) -> None:
        """Delete a cell via the API."""
        _, name = self._parse_condition(condition)
        encoded_name = self._encode(name)
        self._request(
            "DELETE",
            f"/cells/{table_name}/{encoded_name}",
            auth_required=True,
        )

    def create_table(self, table_name: str, columns: dict):
        raise NotImplementedError("create_table() is not supported by the REST API")

    def drop_table(self, table_name: str):
        raise NotImplementedError("drop_table() is not supported by the REST API")
