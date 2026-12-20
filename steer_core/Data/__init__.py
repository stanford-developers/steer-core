# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Data access for STEER packages.

- :class:`DataManager`: the REST client for the STEER data API, and its errors.
- The data-backend registry (:func:`register_data_backend`, :func:`is_development`):
  which domain owns a table, where its local SQLite data lives, and which
  environment variable selects development or production.
- The client seam (:func:`use_client`, :func:`current_client`): bind a per-request
  client that carries the caller's token.
- :class:`RevisionTracker`: cached change markers of the production reference data.
"""

from .client import current_client, use_client
from .DataManager import (
    APIError,
    AuthenticationError,
    ConflictError,
    DataManager,
    DataManagerError,
    ForbiddenError,
    NotFoundError,
)
from .registry import (
    DataBackend,
    backend_for_domain,
    backend_for_table,
    is_development,
    register_data_backend,
    registered_domains,
    unregister_data_backend,
)
from .revisions import RevisionTracker

__all__ = [
    "APIError",
    "AuthenticationError",
    "ConflictError",
    "DataBackend",
    "DataManager",
    "DataManagerError",
    "ForbiddenError",
    "NotFoundError",
    "RevisionTracker",
    "backend_for_domain",
    "backend_for_table",
    "current_client",
    "is_development",
    "register_data_backend",
    "registered_domains",
    "unregister_data_backend",
    "use_client",
]
