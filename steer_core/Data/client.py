# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The client seam: bind a REST client to the current request (context).

A web app serves many users at once, so the caller's token must travel with the
request, never on the ``DataManager`` class. The app binds a client that carries
the caller's token on the instance, and code deep inside the engine
(``SerializerMixin.from_database`` in production) picks it up:

```python
from steer_core.Data import DataManager, use_client

with use_client(DataManager(jwt_token=request_token)):
    cell = Cell.from_database("My design")  # read with the caller's token
```

The binding lives in a :class:`contextvars.ContextVar`, so it is private to the
current thread or asyncio task. It follows the context into worker threads that
copy it, such as ``asyncio.to_thread``; a plain new thread starts unbound.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Optional

_CURRENT_CLIENT: ContextVar[Optional[Any]] = ContextVar(
    "steer_core_data_client", default=None
)


@contextmanager
def use_client(client: Optional[Any]) -> Iterator[Optional[Any]]:
    """Bind ``client`` as the current REST client until the block exits.

    Bindings nest: the previous client (or none) is restored on exit, also when the
    block raises. ``use_client(None)`` unbinds for the block, so production reads
    fall back to a new anonymous ``DataManager``.

    Args:
        client: A ``steer_core.Data.DataManager`` (or subclass, or any object with
            its ``get_item`` / ``get_unique_values`` methods), usually created per
            request with ``DataManager(jwt_token=token)``.

    Yields:
        The bound client.
    """
    token = _CURRENT_CLIENT.set(client)
    try:
        yield client
    finally:
        _CURRENT_CLIENT.reset(token)


def current_client() -> Optional[Any]:
    """The client bound by the innermost :func:`use_client`, or ``None``."""
    return _CURRENT_CLIENT.get()
