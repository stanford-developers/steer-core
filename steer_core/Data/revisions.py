# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Change markers ("revisions") of the production reference data, cached.

The data API answers ``GET /revisions`` (anonymous) with a short hash per visible
item and per table:

```json
{"opencell": {"cathode_materials": {"revision": "<16 hex>",
                                    "items": {"NMC811": "<16 hex>"}}},
 "openbess": {"containers": {"revision": "<16 hex>", "items": {}}}}
```

An item's revision changes whenever any of its stored attributes changes; a
table's revision changes whenever any of its items does, or one is added or
removed. An app keys its caches on them, so every worker notices a change to
production data within the tracker's ``ttl``:

```python
from steer_core.Data import RevisionTracker

revisions = RevisionTracker()  # one per process

def cathode_options():
    key = ("cathode_materials", revisions.table("cathode_materials"))
    ...  # serve the cached listing for this key, or rebuild it
```
"""

from __future__ import annotations

import copy
import importlib.metadata
import logging
import re
import threading
import time
from typing import Any, Callable, Optional

from .registry import (
    OPENCELL_DOMAIN,
    OPENCELL_SQLITE_MODULE,
    backend_for_domain,
    backend_for_table,
    is_development,
    registered_domains,
)

logger = logging.getLogger(__name__)

# A URL query string: presigned URLs carry credentials in theirs.
_QUERY = re.compile(r"\?[^\s'\"<>()]+")
_MAX_LOGGED = 500


def _anonymous_client() -> Any:
    """The default client: a new ``DataManager`` (``/revisions`` is anonymous)."""
    from .DataManager import DataManager

    return DataManager()


def _describe(exc: BaseException) -> str:
    """``exc`` for the log: its type and message, query strings removed, bounded."""
    text = _QUERY.sub("?<redacted>", f"{type(exc).__name__}: {exc}")
    return text if len(text) <= _MAX_LOGGED else text[:_MAX_LOGGED] + "..."


class RevisionTracker:
    """Cached change markers of the reference data, fetched lazily and safely.

    A table's domain comes from the data-backend registry; a table nobody
    registered belongs to ``opencell``.

    - **Production** (``not is_development(domain)``): the answer of
      ``client.revisions()`` is cached for ``ttl`` seconds and fetched again on
      the first lookup after that. At most one fetch runs at a time: lookups
      made meanwhile answer from the last snapshot.
    - **Development**: no network call. Every table and item of the domain
      answers ``"dev:<package>@<version>"``, the version of the package that
      provides the domain's local SQLite database (e.g.
      ``"dev:steer_opencell_data@0.1.17"``), or ``"dev"`` when that package is
      not installed.

    Lookups never raise. When a fetch fails, the last snapshot keeps answering
    (``None`` before the first success), no fetch is tried again for
    ``retry_after`` seconds, and one warning is logged per streak of failures.
    ``None`` means "unknown": do not treat it as a revision that never changes.

    **Lookups can block.** The lookup that starts a fetch waits for it: about
    ``timeout`` seconds per address tried against a hung API (``requests``
    applies the timeout to each connection attempt and to each read), once per
    ``ttl``, and once per ``retry_after`` while the API keeps failing. Call the
    lookups from a worker thread (FastAPI sync endpoints run in the threadpool),
    never on the event loop.

    Args:
        client_factory: Returns the client to fetch with; called once per fetch.
            The client needs a ``revisions(timeout=...)`` method (a plain
            ``revisions()`` when ``timeout`` is ``None``). Defaults to a new
            ``DataManager()``, which reads ``API_URL``.
        ttl: Seconds a fetched snapshot stays fresh.
        retry_after: Seconds to wait after a failed fetch before trying again.
        timeout: Seconds a fetch may wait on the API, passed to
            ``client.revisions(timeout=...)``. ``None`` calls ``revisions()``
            with the client's own default.
        clock: A monotonic clock in seconds (for tests).
    """

    def __init__(
        self,
        *,
        client_factory: Optional[Callable[[], Any]] = None,
        ttl: float = 60.0,
        retry_after: float = 30.0,
        timeout: Optional[float] = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl < 0 or retry_after < 0:
            raise ValueError("ttl and retry_after must not be negative")
        if timeout is not None and not timeout > 0:
            raise ValueError("timeout must be positive, or None")
        self._client_factory = client_factory or _anonymous_client
        self._ttl = float(ttl)
        self._retry_after = float(retry_after)
        self._timeout = None if timeout is None else float(timeout)
        self._clock = clock

        self._lock = threading.Lock()  # guards the fields below
        self._fetch_lock = threading.Lock()  # held while a fetch runs
        self._snapshot: dict = {}
        self._fetched_at: Optional[float] = None
        self._retry_at = float("-inf")
        self._stale = False
        self._generation = 0  # bumped by invalidate()
        self._failing = False
        self._dev_tokens: dict[str, str] = {}

    # -- Lookups ----------------------------------------------------------

    def table(self, table: str) -> Optional[str]:
        """The revision of ``table``, or ``None`` when unknown."""
        try:
            domain, dev_token = self._resolve(table)
            if dev_token is not None:
                return dev_token
            entry = self._entry(self._current(), domain, table)
            revision = entry.get("revision") if entry is not None else None
            return revision if isinstance(revision, str) else None
        except Exception:  # noqa: BLE001 - a lookup never raises
            logger.debug("Revision lookup for %r failed", table, exc_info=True)
            return None

    def item(self, table: str, name: str) -> Optional[str]:
        """The revision of the item ``name`` in ``table``, or ``None`` when unknown.

        ``None`` also when the item is not visible to anonymous readers (e.g. a
        private cell) or does not exist.
        """
        try:
            domain, dev_token = self._resolve(table)
            if dev_token is not None:
                return dev_token
            entry = self._entry(self._current(), domain, table)
            items = entry.get("items") if entry is not None else None
            revision = items.get(name) if isinstance(items, dict) else None
            return revision if isinstance(revision, str) else None
        except Exception:  # noqa: BLE001 - a lookup never raises
            logger.debug("Revision lookup for %r/%r failed", table, name, exc_info=True)
            return None

    def snapshot(self) -> dict:
        """A copy of the production domains' revisions, as last fetched.

        ``{domain: {table: {"revision": str, "items": {name: str}}}}``, fetched
        first when stale. Domains in development are left out, and when every
        known domain is in development nothing is fetched and the answer is
        ``{}``.
        """
        try:
            known = set(registered_domains()) | {OPENCELL_DOMAIN}
            if all(is_development(domain) for domain in known):
                return {}
            current = self._current()
            return {
                domain: copy.deepcopy(tables)
                for domain, tables in current.items()
                if not is_development(domain)
            }
        except Exception:  # noqa: BLE001 - a lookup never raises
            logger.debug("Revision snapshot failed", exc_info=True)
            return {}

    def invalidate(self) -> None:
        """Make the next lookup fetch again (e.g. after this process wrote data).

        The last snapshot keeps answering until that fetch succeeds, and a
        failure's ``retry_after`` wait still applies.

        Caveat: the data API memoizes ``/revisions`` for about 5 seconds, so a
        fetch right after this process's own write can still get the answer
        from before the write, and the tracker then keeps it for ``ttl``. After
        a write, also drop the cache entries it affects directly, or call
        ``invalidate()`` again once those seconds have passed.
        """
        with self._lock:
            self._stale = True
            self._generation += 1
            self._dev_tokens.clear()

    # -- Internals --------------------------------------------------------

    def _resolve(self, table: str) -> tuple[str, Optional[str]]:
        """``(domain, dev token)`` of ``table``; the token is ``None`` in production."""
        backend = backend_for_table(table) or backend_for_domain(OPENCELL_DOMAIN)
        domain = backend.domain if backend is not None else OPENCELL_DOMAIN
        if not is_development(domain):
            return domain, None
        module = (
            backend.sqlite_module if backend is not None else OPENCELL_SQLITE_MODULE
        )
        return domain, self._dev_token(module)

    def _dev_token(self, module: str) -> str:
        with self._lock:
            token = self._dev_tokens.get(module)
        if token is None:
            package = module.split(".", 1)[0]
            try:
                token = f"dev:{package}@{importlib.metadata.version(package)}"
            except Exception:  # noqa: BLE001 - not installed, or no metadata
                token = "dev"
            with self._lock:
                self._dev_tokens[module] = token
        return token

    @staticmethod
    def _entry(snapshot: dict, domain: str, table: str) -> Optional[dict]:
        tables = snapshot.get(domain)
        entry = tables.get(table) if isinstance(tables, dict) else None
        return entry if isinstance(entry, dict) else None

    def _due(self, now: float) -> bool:
        """Whether a fetch should start now. Call with ``self._lock`` held."""
        stale = (
            self._stale
            or self._fetched_at is None
            or now - self._fetched_at >= self._ttl
        )
        return stale and now >= self._retry_at

    def _current(self) -> dict:
        """The snapshot, fetched first when it is due and no other fetch runs."""
        with self._lock:
            if not self._due(self._clock()):
                return self._snapshot
        if not self._fetch_lock.acquire(blocking=False):
            with self._lock:  # another thread is fetching: answer from the last one
                return self._snapshot
        try:
            with self._lock:
                if not self._due(self._clock()):  # a fetch just finished
                    return self._snapshot
                generation = self._generation
            return self._fetch(generation)
        finally:
            self._fetch_lock.release()

    def _fetch(self, generation: int) -> dict:
        try:
            client = self._client_factory()
            if self._timeout is None:
                revisions = client.revisions()
            else:
                revisions = client.revisions(timeout=self._timeout)
            if not isinstance(revisions, dict):
                raise TypeError(
                    f"revisions() returned {type(revisions).__name__}, not a dict"
                )
        except Exception as exc:  # noqa: BLE001 - keep the last snapshot
            with self._lock:
                self._retry_at = self._clock() + self._retry_after
                first = not self._failing
                self._failing = True
                snapshot = self._snapshot
            if first:
                logger.warning(
                    "Fetching data revisions failed; using the last snapshot and "
                    "retrying in %g s: %s",
                    self._retry_after,
                    _describe(exc),
                )
            return snapshot

        with self._lock:
            self._snapshot = revisions
            self._fetched_at = self._clock()
            self._retry_at = float("-inf")
            if self._generation == generation:  # no invalidate() since it started
                self._stale = False
            recovered = self._failing
            self._failing = False
        if recovered:
            logger.info("Fetching data revisions works again")
        return revisions
