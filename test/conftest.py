# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared fixtures for steer-core tests."""

import numpy as np
import pytest

from steer_core.Mixins.TypeChecker import ValidationMixin
from steer_core.Mixins.Datum import DatumMixin
from steer_core.Mixins.Dunder import DunderMixin
from steer_core.Mixins.Serializer import SerializerMixin
from steer_core.Mixins.Propagation import PropagationMixin


class SampleObject(
    ValidationMixin,
    DatumMixin,
    DunderMixin,
    SerializerMixin,
    PropagationMixin,
):
    """Minimal concrete class composing multiple mixins for testing."""

    def __init__(self, name: str = "test", value: float = 1.0):
        self._name = name
        self._value = value
        self._datum = (0.0, 0.0, 0.0)
        self._update_properties = True
        self._parent = None
        self._parent_attr_name = None

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, value: str):
        self._name = value

    @property
    def value(self) -> float:
        return self._value

    @value.setter
    def value(self, v: float):
        self._value = v

    def _calculate_all_properties(self):
        """Stub for recalculation hooks."""
        pass


@pytest.fixture
def sample_obj():
    """Return a fresh SampleObject."""
    return SampleObject()


_DATA_MANAGER_CLASS_STATE = (
    "_token",
    "_material_tables",
    "_cell_tables",
    "_material_meta_cols",
    "_cell_meta_cols",
)


@pytest.fixture
def isolated_registry():
    """Restore the data-backend registry and DataManager's class state afterwards.

    Yields the registry module. A test may register, re-register or unregister
    any domain (``opencell`` included) without leaking into other tests.
    """
    from steer_core.Data import registry
    from steer_core.Data.DataManager import DataManager

    saved_class = {
        name: DataManager.__dict__[name] for name in _DATA_MANAGER_CLASS_STATE
    }
    with registry._LOCK:
        saved_backends = dict(registry._BACKENDS)
        saved_owners = dict(registry._OWNERS)
    try:
        yield registry
    finally:
        with registry._LOCK:
            registry._BACKENDS.clear()
            registry._BACKENDS.update(saved_backends)
            registry._OWNERS.clear()
            registry._OWNERS.update(saved_owners)
        for name, value in saved_class.items():
            setattr(DataManager, name, value)


@pytest.fixture
def sample_coords_2d():
    """Simple 2D coordinate array."""
    return np.array([
        [0.0, 0.0],
        [1.0, 0.0],
        [1.0, 1.0],
        [0.0, 1.0],
    ])


@pytest.fixture
def sample_coords_3d():
    """Simple 3D coordinate array (unit square in XY plane)."""
    return np.array([
        [0.0, 0.0, 0.0],
        [1.0, 0.0, 0.0],
        [1.0, 1.0, 0.0],
        [0.0, 1.0, 0.0],
    ])
