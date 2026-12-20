# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The data-backend registry: which domain owns a table, and how to reach it.

A *domain* is a family of tables that is stored and served together: ``opencell``
(materials and cells), ``openbess``, ``core-data``. Each domain is registered once
per process, usually when the package that reads it is imported:

```python
from steer_core.Data import register_data_backend

register_data_backend(
    "openbess",
    tables={"containers", "cell_defaults"},
    sqlite_module="steer_openbess_data.DataManager",
    env_var="OPENBESS_ENV",
)
```

The registry answers three questions for the rest of steer-core:

- **Routing.** The REST client (:class:`steer_core.Data.DataManager`) reads a table
  under ``/{route}/{table}``. A table's route defaults to its domain's name;
  OpenCell's tables keep their ``/materials`` and ``/cells`` routes.
- **Local data.** In development, ``SerializerMixin.from_database`` imports the
  domain's ``sqlite_module`` and reads its ``DataManager`` class.
- **Mode.** :func:`is_development` reads the domain's own environment variable
  when it has one and it is set, and ``OPENCELL_ENV`` otherwise.

``steer_core.Data.DataManager.register_tables`` registers the ``opencell`` domain.
Every function here is thread-safe.
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Iterable, Mapping, Optional

#: The domain of OpenCell's materials and cells, and of any table nobody registered.
OPENCELL_DOMAIN = "opencell"

#: OpenCell's local SQLite module (the ``steer-opencell-data`` wheel).
OPENCELL_SQLITE_MODULE = "steer_opencell_data.DataManager"

#: How a local SQLite ``DataManager`` filters rows by name: ``where={"name": ...}``
#: (bound parameters) or ``condition="name = '...'"`` (SQL text).
SQLITE_LOOKUPS = ("where", "condition")

# A domain or table name, also one segment of a URL path.
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
# A route: one or more name segments separated by "/".
_ROUTE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*(?:/[A-Za-z0-9_][A-Za-z0-9_-]*)*")
_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_ENV_VAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class DataBackend:
    """One registered domain: its tables, their routes and its local data.

    Build one through :func:`register_data_backend`. Constructing it directly
    validates and normalises the fields: ``tables`` becomes a ``frozenset``, and
    ``routes`` becomes a read-only mapping that names every table (a table with no
    route of its own is routed under the domain's name).

    Attributes:
        domain: The domain's name (``"openbess"``). It is also the default route,
            and the key of this domain in the ``/revisions`` answer.
        tables: The table names this domain owns.
        routes: Table name to URL prefix: the REST client reads ``table`` under
            ``/{routes[table]}/{table}``.
        sqlite_module: Dotted path of the module whose ``DataManager`` class reads
            the local SQLite database in development.
        sqlite_lookup: ``"where"`` when that ``DataManager.get_data`` takes
            ``where={"name": name}`` (bound parameters), ``"condition"`` when it
            takes ``condition="name = '...'"`` (SQL text).
        env_var: The environment variable (``development`` or ``production``) that
            selects this domain's mode; ``OPENCELL_ENV`` decides when it is
            ``None`` or unset.
    """

    domain: str
    tables: frozenset
    routes: Mapping[str, str] = field(hash=False)
    sqlite_module: str
    sqlite_lookup: str = "where"
    env_var: Optional[str] = None

    def __post_init__(self) -> None:
        domain = self.domain
        if not isinstance(domain, str) or not _NAME.fullmatch(domain):
            raise ValueError(
                f"Invalid data backend domain {domain!r}: use letters, digits, "
                "'_' and '-'."
            )

        if isinstance(self.tables, (str, bytes)):
            raise TypeError(
                "tables must be a collection of table names, not a single string"
            )
        tables = frozenset(self.tables)
        bad = sorted(
            repr(t) for t in tables if not isinstance(t, str) or not _NAME.fullmatch(t)
        )
        if bad:
            raise ValueError(
                f"Invalid table name(s) for the {domain!r} data backend: "
                f"{', '.join(bad)}"
            )

        given = dict(self.routes or {})
        unknown = sorted(repr(t) for t in set(given) - tables)
        if unknown:
            raise ValueError(
                f"Routes name table(s) the {domain!r} data backend does not own: "
                f"{', '.join(unknown)}"
            )
        for table, prefix in given.items():
            if not isinstance(prefix, str) or not _ROUTE.fullmatch(prefix):
                raise ValueError(
                    f"Invalid route {prefix!r} for table {table!r}: use path "
                    "segments of letters, digits, '_' and '-', with no leading or "
                    "trailing '/'."
                )
        routes = {table: given.get(table, domain) for table in sorted(tables)}

        if not isinstance(self.sqlite_module, str) or not _MODULE.fullmatch(
            self.sqlite_module
        ):
            raise ValueError(
                f"Invalid sqlite_module {self.sqlite_module!r}: give a dotted module "
                "path such as 'steer_openbess_data.DataManager'."
            )
        if self.sqlite_lookup not in SQLITE_LOOKUPS:
            raise ValueError(
                f"Invalid sqlite_lookup {self.sqlite_lookup!r}: use one of "
                f"{', '.join(SQLITE_LOOKUPS)}."
            )
        if self.env_var is not None and (
            not isinstance(self.env_var, str) or not _ENV_VAR.fullmatch(self.env_var)
        ):
            raise ValueError(f"Invalid env_var {self.env_var!r}")

        object.__setattr__(self, "tables", tables)
        object.__setattr__(self, "routes", MappingProxyType(routes))

    def __reduce__(self):
        # The read-only routes mapping cannot be pickled or deep-copied as it is.
        return (
            type(self),
            (
                self.domain,
                self.tables,
                dict(self.routes),
                self.sqlite_module,
                self.sqlite_lookup,
                self.env_var,
            ),
        )


_LOCK = threading.Lock()
_BACKENDS: dict[str, DataBackend] = {}  # domain -> backend
_OWNERS: dict[str, str] = {}  # table -> domain


def register_data_backend(
    domain: str,
    *,
    tables: Iterable[str],
    sqlite_module: str,
    sqlite_lookup: str = "where",
    routes: Optional[Mapping[str, str]] = None,
    env_var: Optional[str] = None,
) -> DataBackend:
    """Register (or re-register) the data backend of ``domain``.

    Registering is idempotent per domain: registering a domain again replaces that
    domain's entry and leaves every other domain as it was. Registering exactly what
    is already registered changes nothing and is cheap, so a package may call this
    on every import or constructor.

    Args:
        domain: The domain's name, e.g. ``"openbess"``.
        tables: The table names the domain owns (any iterable of strings; the keys
            of a ``{table: description}`` dict work too).
        sqlite_module: Dotted path of the module whose ``DataManager`` class reads
            the local SQLite database in development.
        sqlite_lookup: ``"where"`` (default) or ``"condition"``: how that
            ``DataManager.get_data`` filters by name (see :class:`DataBackend`).
        routes: URL prefix per table, for tables not served under
            ``/{domain}/{table}``. Every other table is routed under the domain.
        env_var: The environment variable that selects this domain's mode
            (``development`` or ``production``). ``OPENCELL_ENV`` decides when it
            is omitted or unset.

    Returns:
        The registered :class:`DataBackend`.

    Raises:
        ValueError: A table is already owned by another domain, or a field is
            invalid. Nothing is registered then.
    """
    backend = DataBackend(
        domain=domain,
        tables=tables,
        routes=routes if routes is not None else {},
        sqlite_module=sqlite_module,
        sqlite_lookup=sqlite_lookup,
        env_var=env_var,
    )
    with _LOCK:
        current = _BACKENDS.get(backend.domain)
        if current == backend:
            return current
        taken = sorted(
            table
            for table in backend.tables
            if _OWNERS.get(table, backend.domain) != backend.domain
        )
        if taken:
            owners = ", ".join(f"{t!r} (owned by {_OWNERS[t]!r})" for t in taken)
            raise ValueError(
                f"Cannot register the {backend.domain!r} data backend: {owners}. "
                "A table belongs to one domain only."
            )
        if current is not None:
            for table in current.tables:
                _OWNERS.pop(table, None)
        for table in backend.tables:
            _OWNERS[table] = backend.domain
        _BACKENDS[backend.domain] = backend
    return backend


def unregister_data_backend(domain: str) -> Optional[DataBackend]:
    """Remove ``domain`` from the registry, for tests.

    Returns the removed :class:`DataBackend`, or ``None`` when the domain was not
    registered. ``DataManager``'s legacy class-level table sets (written by
    ``register_tables``) are left as they are.
    """
    with _LOCK:
        backend = _BACKENDS.pop(domain, None)
        if backend is not None:
            for table in backend.tables:
                if _OWNERS.get(table) == domain:
                    del _OWNERS[table]
    return backend


def backend_for_table(table: str) -> Optional[DataBackend]:
    """The :class:`DataBackend` that owns ``table``, or ``None`` if none does."""
    with _LOCK:
        domain = _OWNERS.get(table)
        return _BACKENDS.get(domain) if domain is not None else None


def backend_for_domain(domain: str) -> Optional[DataBackend]:
    """The :class:`DataBackend` registered for ``domain``, or ``None``."""
    with _LOCK:
        return _BACKENDS.get(domain)


def registered_domains() -> tuple[str, ...]:
    """The registered domains' names, sorted."""
    with _LOCK:
        return tuple(sorted(_BACKENDS))


def _registered_tables() -> frozenset:
    """Every table any domain owns."""
    with _LOCK:
        return frozenset(_OWNERS)


def _domain_setting(domain: Optional[str]) -> Optional[tuple[str, str]]:
    """``(variable, value)`` of ``domain``'s own mode variable, when it decides.

    It does not decide (``None``) when ``domain`` is ``None`` or unregistered, has
    no ``env_var``, or the variable is unset or blank.
    """
    if domain is None:
        return None
    backend = backend_for_domain(domain)
    if backend is None or not backend.env_var:
        return None
    value = os.environ.get(backend.env_var, "").strip()
    return (backend.env_var, value) if value else None


def _mode_variable(domain: Optional[str] = None) -> str:
    """The name of the environment variable that decides ``domain``'s mode."""
    setting = _domain_setting(domain)
    return setting[0] if setting is not None else "OPENCELL_ENV"


def is_development(domain: Optional[str] = None) -> bool:
    """Whether data is read from the local SQLite database rather than the REST API.

    With a ``domain`` whose backend names an ``env_var`` that is set (not blank),
    that variable decides: ``development`` (any case) means development, anything
    else production. Otherwise ``OPENCELL_ENV`` decides, exactly as before 0.2.28:

    - ``development`` (default, also when unset): the local SQLite database via
      ``steer_opencell_data`` (or the domain's ``sqlite_module``). No network
      calls; works offline. Use it when developing new data locally before
      publishing it with the data package's migration CLI.
    - ``production``: the REST API via ``steer_core.Data.DataManager``, which
      requires the ``API_URL`` environment variable. Full auth flow with Cognito.

    Args:
        domain: The domain to ask about, e.g. ``"openbess"``. ``None`` (the
            default) asks about OpenCell, i.e. reads ``OPENCELL_ENV``.
    """
    setting = _domain_setting(domain)
    if setting is not None:
        return setting[1].lower() == "development"
    return os.environ.get("OPENCELL_ENV", "development").lower() == "development"
