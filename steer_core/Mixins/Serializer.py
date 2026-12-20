# SPDX-FileCopyrightText: 2024-2026 Stanford University
# SPDX-License-Identifier: AGPL-3.0-or-later

import functools
import importlib
import logging
import os
import msgpack
import msgpack_numpy as m
import lz4.frame
import zlib
import numpy as np
from typing import TypeVar, Any
from datetime import datetime, timedelta
from enum import Enum

# Capture the unpatched msgpack reader BEFORE m.patch() replaces it. m.patch()
# installs msgpack_numpy.decode as the global object_hook, and that decoder calls
# pickle.loads on object-dtype ('O') numpy arrays. pickle.loads runs arbitrary
# code, so an untrusted payload could execute code during unpack. The patched
# reader also wraps any object_hook a caller passes (it runs decode *first*), so
# a caller cannot make unpack safe by passing a hook — the reader itself must be
# replaced. See _safe_unpackb below.
_raw_unpackb = msgpack.unpackb

# Patch msgpack for numpy support once at module import (encoding + decoding).
m.patch()


class UnsafeObjectArrayError(ValueError):
    """A payload asked to decode an object-dtype ('O') numpy array.

    That decode path calls ``pickle.loads``, which runs arbitrary code. No cell
    design uses object-dtype arrays, so this shape only appears in a hostile
    payload and is refused.
    """


def _safe_decode(obj: Any, chain: Any = None) -> Any:
    """Object hook that decodes numeric numpy arrays but refuses object arrays.

    ``msgpack_numpy.decode`` calls ``pickle.loads`` when a map declares an
    object-dtype array (``b'kind' == b'O'``). This wrapper rejects that shape
    before ``decode`` can reach the pickle branch, and delegates every other map
    (numeric/void arrays, complex numbers, plain dicts) to the normal decoder.
    """
    if isinstance(obj, dict) and b'nd' in obj and obj.get(b'kind') == b'O':
        raise UnsafeObjectArrayError(
            "object-dtype ('O') numpy arrays are not allowed"
        )
    return m.decode(obj, chain=chain)


def _safe_unpackb(packed: bytes, **kwargs: Any) -> Any:
    """Drop-in replacement for the patched ``msgpack.unpackb`` that cannot pickle.

    Uses the unpatched reader with :func:`_safe_decode` as the object hook, so
    numeric numpy arrays still round-trip while the pickle path stays closed.
    """
    chain = kwargs.pop('object_hook', None)
    kwargs['object_hook'] = functools.partial(_safe_decode, chain=chain)
    return _raw_unpackb(packed, **kwargs)


# Re-override the readers that m.patch() made unsafe. Writing (packb) is
# unchanged, so serialization of numpy arrays still works. Every msgpack read in
# the process now refuses object-dtype arrays instead of unpickling them.
msgpack.unpackb = _safe_unpackb
msgpack.loads = _safe_unpackb


# numpy dtype kinds that cannot be exported through the buffer protocol.
_NO_BUFFER_KINDS = 'Mm'


def _portable_array(values: Any) -> Any:
    """Return ``values`` in a form msgpack_numpy can pack on every platform.

    msgpack_numpy takes an array's bytes through the buffer protocol
    (``ndarray.data``) everywhere except macOS, where it calls ``tobytes()``, and
    numpy refuses to export a ``datetime64`` or ``timedelta64`` array as a buffer
    ("cannot include dtype 'M' in a buffer"). So packing such an array worked on
    macOS and raised ``ValueError`` on Linux and Windows.

    Such an array is returned as the map msgpack_numpy's own encoder writes for
    it, with the bytes taken by ``tobytes()``. That is byte for byte what macOS
    always produced, and the decoder turns it back into the same array, so
    reading is unchanged. Anything else is returned as it is.
    """
    if isinstance(values, np.ndarray) and values.dtype.kind in _NO_BUFFER_KINDS:
        return {
            b'nd': True,
            b'type': values.dtype.str,
            b'kind': b'',
            b'shape': values.shape,
            b'data': values.tobytes(),
        }
    return values

# Module-level cache for imported modules (avoids repeated importlib calls).
# Only ever holds paths that passed _get_class's allowlist + type checks, so a
# cache hit is safe to return without re-validating.
_module_cache: dict[str, type] = {}

T = TypeVar('T', bound='SerializerMixin')


class UnsafeClassPathError(ValueError):
    """A serialized payload named a class that may not be reconstructed.

    Deserialization resolves class paths taken *from the payload*, so an
    untrusted file would otherwise choose which module gets imported and which
    callable gets invoked. Raised as a ``ValueError`` subclass so existing
    callers that catch ``ValueError`` around ``deserialize`` keep working.
    """


class MissingClassError(ValueError):
    """A serialized payload named a class that the installed code does not have.

    The payload stores a class as a reference (its module path), never as code.
    When the class was moved or renamed after the payload was written, register
    the old path with :func:`register_class_alias`. Raised as a ``ValueError``
    subclass for the same reason as :class:`UnsafeClassPathError`.
    """


class SchemaVersionError(ValueError):
    """A serialized payload is newer than the installed class can read.

    The payload's ``__schema_version__`` is above the class's
    ``_schema_version``, so it may hold attributes that this code does not know.
    Update the package instead of loading a partial object.
    """


# Top-level packages whose classes may be reconstructed from a serialized
# payload. Deserialization is a code-execution boundary: ``_get_class`` imports
# the named module and the ``__enum__`` branch *calls* the resolved object with a
# value from the payload, so without this gate a crafted file could reach any
# importable callable (e.g. ``os.system``). Every class in every cell shipped in
# the OpenCell database resolves under ``steer_opencell_design``; the sibling
# roots are listed because steer-core is shared across the STEER packages.
_ALLOWED_CLASS_ROOTS: set[str] = {
    'steer_core',
    'steer_materials',
    'steer_opencell_design',
}


def allow_class_roots(*roots: str) -> None:
    """Permit ``roots`` as top-level packages in serialized class paths.

    For downstream packages that define their own ``SerializerMixin`` subclasses
    and need them to survive a round trip. Keep the set as small as possible —
    every added root widens the deserialization trust boundary.
    """
    _ALLOWED_CLASS_ROOTS.update(roots)


# Old class path -> new class path, for classes that moved or were renamed after
# payloads were written. Filled only by code (register_class_alias), never by a
# payload, so the allowlist check applies to the new path only.
_CLASS_ALIASES: dict[str, str] = {}


def register_class_alias(old_path: str, new_path: str) -> None:
    """Load payloads that name ``old_path`` as the class at ``new_path``.

    Call it from the package that moved the class, at import time. Aliases
    chain: ``a -> b`` and ``b -> c`` load ``a`` as ``c``.

    Raises:
        ValueError: If a path is malformed, or the alias would make a cycle.
    """
    for path in (old_path, new_path):
        if not isinstance(path, str) or '.' not in path:
            raise ValueError(f"Class paths must be dotted module paths, got {path!r}")
    path = new_path
    while path is not None:
        if path == old_path:
            raise ValueError(f"Alias {old_path!r} -> {new_path!r} makes a cycle")
        path = _CLASS_ALIASES.get(path)
    _CLASS_ALIASES[old_path] = new_path
    # A cached path can sit anywhere on a chain that this alias extends
    _module_cache.clear()


def _resolve_alias(class_path: str) -> str:
    """Follow the alias chain from ``class_path`` to its current path.

    ``register_class_alias`` refuses cycles, so the chain always ends.
    """
    while class_path in _CLASS_ALIASES:
        class_path = _CLASS_ALIASES[class_path]
    return class_path


def _class_path(cls: type) -> str:
    """Return the reference that a payload stores for ``cls``."""
    return f"{cls.__module__}.{cls.__name__}"


def _get_class(class_path: str) -> type:
    """Resolve an allowlisted class from a serialized module path, with caching.

    Raises:
        UnsafeClassPathError: If ``class_path`` is malformed, rooted outside
            :data:`_ALLOWED_CLASS_ROOTS`, or does not name a class.
        MissingClassError: If the module or the class no longer exists.
    """
    cached = _module_cache.get(class_path)
    if cached is not None:
        return cached

    if not isinstance(class_path, str) or '.' not in class_path:
        raise UnsafeClassPathError(
            f"Serialized data named a malformed class path: {class_path!r}"
        )

    saved_path = class_path
    class_path = _resolve_alias(class_path)

    root = class_path.split('.', 1)[0]
    if root not in _ALLOWED_CLASS_ROOTS:
        raise UnsafeClassPathError(
            f"Serialized data named a class outside the allowed packages: "
            f"{class_path!r} (allowed roots: {sorted(_ALLOWED_CLASS_ROOTS)})"
        )

    module_name, class_name = class_path.rsplit('.', 1)
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        # Only a missing module on the path itself means "class removed". A
        # missing dependency inside an existing module is a different fault.
        missing = error.name or ''
        if not (module_name == missing or module_name.startswith(missing + '.')):
            raise
        raise MissingClassError(_missing_class_message(saved_path, class_path)) from error
    if not hasattr(module, class_name):
        raise MissingClassError(_missing_class_message(saved_path, class_path))
    obj = getattr(module, class_name)
    if not isinstance(obj, type):
        # Guards against a path that resolves to a plain function or any other
        # callable — only classes are ever serialized.
        raise UnsafeClassPathError(
            f"Serialized data named {class_path!r}, which is not a class."
        )

    _module_cache[saved_path] = obj
    return obj


def _missing_class_message(saved_path: str, class_path: str) -> str:
    via = f" (alias of {saved_path!r})" if saved_path != class_path else ""
    return (
        f"Serialized data named the class {class_path!r}{via}, which the installed "
        "code does not have. If the class moved or was renamed, call "
        "register_class_alias(old_path, new_path)."
    )


def _get_serializable_class(class_path: str) -> type:
    """Resolve a class path that must name a :class:`SerializerMixin` subclass."""
    obj = _get_class(class_path)
    if not issubclass(obj, SerializerMixin):
        raise UnsafeClassPathError(
            f"Serialized data named {class_path!r} as an object, but it is not a "
            "SerializerMixin subclass."
        )
    return obj


def _get_enum_class(class_path: str) -> type:
    """Resolve a class path that must name an :class:`~enum.Enum` subclass.

    The ``__enum__`` branch calls the resolved class with a value from the
    payload, so restricting it to real enums is what makes that call safe:
    ``SomeEnum(value)`` is a member lookup, not arbitrary construction.
    """
    obj = _get_class(class_path)
    if not issubclass(obj, Enum):
        raise UnsafeClassPathError(
            f"Serialized data named {class_path!r} as an enum, but it is not an "
            "Enum subclass."
        )
    return obj


logger = logging.getLogger(__name__)

# from_database's hint when steer-opencell-data is missing (unchanged since 0.2.x).
_OPENCELL_DATA_HINT = (
    "Development mode (OPENCELL_ENV=development, the default) "
    "requires the 'steer-opencell-data' package, which provides "
    "the local SQLite database. It is not on PyPI; install it "
    "with Git LFS available: 'pip install "
    "git+https://github.com/stanford-developers/steer-opencell-data.git', "
    "or set OPENCELL_ENV=production and API_URL to use the REST API."
)


def _local_data_hint(module_path: str, backend: Any) -> str:
    """The ImportError message when a development read's SQLite module is missing."""
    from steer_core.Data.registry import OPENCELL_SQLITE_MODULE, _mode_variable

    if module_path == OPENCELL_SQLITE_MODULE or backend is None:
        return _OPENCELL_DATA_HINT
    variable = _mode_variable(backend.domain)
    default = (
        ", the default"
        if variable == "OPENCELL_ENV" and "OPENCELL_ENV" not in os.environ
        else ""
    )
    package = module_path.split(".", 1)[0]
    return (
        f"Development mode ({variable}=development{default}) requires the "
        f"'{package.replace('_', '-')}' package ('{module_path}'), which provides "
        f"the local SQLite database of the {backend.domain!r} tables. Install it, "
        f"or set {variable}=production and API_URL to use the REST API."
    )


def _open_local_manager(module_path: str, backend: Any) -> Any:
    """A new instance of the ``DataManager`` class of the module ``module_path``."""
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise ImportError(_local_data_hint(module_path, backend)) from exc
    manager_class = getattr(module, "DataManager", None)
    if manager_class is None:
        raise ImportError(
            f"'{module_path}' has no DataManager class to read the local SQLite "
            "database with."
        )
    return manager_class()


def _close_local_manager(manager: Any) -> None:
    """Close a local ``DataManager`` in the thread that opened it, if it can close."""
    close = getattr(manager, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:
        logger.warning("Closing %s failed", type(manager).__name__, exc_info=True)
        return
    # steer-opencell-data's close() commits first, so a second call raises on the
    # closed connection, and its __del__ calls close() again: drop the connection.
    if hasattr(manager, "_connection"):
        try:
            manager._connection = None
        except AttributeError:  # a read-only property
            pass


class SerializerMixin:

    # Version of the attribute layout that _to_dict writes. Increase it when an
    # attribute is added, removed, renamed, or changes unit, and teach _migrate
    # to update older payloads. Version 0 is not written, so payloads of
    # unversioned classes stay unchanged.
    _schema_version: int = 0

    # Compression markers for backward compatibility
    _MARKER_LZ4 = b'\x02'
    _MARKER_ZLIB = b'\x01'
    _MARKER_NONE = b'\x00'
    
    def serialize(self, compress: bool = True) -> bytes:
        """
        Serialize object using MessagePack with numpy support.

        Args:
            compress: Whether to compress the serialized data (default: True).

        Returns:
            The serialized byte representation of the object.
        """
        # Include class information for proper deserialization
        obj_dict = {
            '_class': _class_path(self.__class__),
            **self._version_marker(),
            **self._to_dict()
        }
        data = msgpack.packb(obj_dict, use_bin_type=True)
        
        if compress:
            # Use LZ4 for fast compression
            return self._MARKER_LZ4 + lz4.frame.compress(data)
        else:
            return self._MARKER_NONE + data
    
    def _serialize_value(self, value: Any) -> Any:
        """
        Recursively serialize a value, handling nested structures.
        Optimized with type-based dispatch for common types.

        Args:
            value: The value to serialize.

        Returns:
            The serialized representation.
        """
        # Fast path: check type directly for common cases
        value_type = type(value)
        
        # Primitive types - return immediately (most common case)
        if value_type in (int, float, str, bool, bytes, type(None)):
            return value
        
        # A class is stored as a reference to its module path, never as code.
        # Checked before the callable test, because every class is callable.
        if isinstance(value, type):
            return {'__type__': _class_path(value)}

        # Skip functions/methods without _to_dict
        if callable(value) and not hasattr(value, '_to_dict'):
            return None
        
        # Objects with _to_dict method (SerializerMixin instances)
        if hasattr(value, '_to_dict'):
            return {
                '__object__': True,
                '_class': _class_path(value.__class__),
                **value._version_marker(),
                **value._to_dict()
            }
        
        # datetime handling
        if value_type is datetime:
            return {'__datetime__': value.isoformat()}

        # timedelta handling
        if value_type is timedelta:
            return {'__timedelta__': value.total_seconds()}
        
        # Pandas DataFrame handling (lazy import to avoid hard dependency)
        try:
            import pandas as pd
            if isinstance(value, pd.DataFrame):
                return self._serialize_dataframe(value)
        except ImportError:
            pass

        # Enum handling
        if isinstance(value, Enum):
            return {
                '__enum__': True,
                'class': _class_path(value.__class__),
                'value': value.value
            }
        
        # Tuple handling
        if value_type is tuple:
            return {
                '__tuple__': True,
                'items': [self._serialize_value(item) for item in value]
            }
        
        # Set handling. Items are sorted by their serialized form, so equal
        # sets give equal payloads whatever their iteration order.
        if value_type is set or value_type is frozenset:
            marker = '__set__' if value_type is set else '__frozenset__'
            return {
                marker: True,
                'items': sorted((self._serialize_value(item) for item in value), key=repr)
            }

        # List handling
        if value_type is list:
            return [self._serialize_value(item) for item in value]
        
        # Dict handling - single pass detection and serialization
        if value_type is dict:
            return self._serialize_dict(value)
        
        # Fallback for other types. Numpy arrays are packed by msgpack_numpy;
        # datetime64 and timedelta64 ones are encoded here first, because
        # msgpack_numpy cannot pack them outside macOS (see _portable_array).
        return _portable_array(value)
    
    def _serialize_dataframe(self, df) -> dict:
        """
        Serialize a pandas DataFrame to a dictionary representation.
        Stores columns as numpy arrays to leverage msgpack_numpy for
        efficient dtype-preserving serialization. Datetime and timedelta
        columns (and such an index) go through ``_portable_array``, so they
        pack on Linux and Windows as they do on macOS.

        Args:
            df: The DataFrame to serialize.

        Returns:
            Dictionary with '__dataframe__' marker and column/index data.
        """
        result = {
            '__dataframe__': True,
            'columns': list(df.columns),
            'data': {col: _portable_array(df[col].to_numpy()) for col in df.columns},
            'index_values': _portable_array(df.index.to_numpy()),
            'index_name': df.index.name,
        }
        # Preserve MultiIndex if present
        import pandas as pd
        if isinstance(df.index, pd.MultiIndex):
            result['__multiindex__'] = True
            result['index_values'] = [level.tolist() for level in df.index.levels]
            result['index_codes'] = [codes.tolist() for codes in df.index.codes]
            result['index_names'] = list(df.index.names)
        return result

    def _serialize_dict(self, d: dict) -> dict:
        """
        Serialize dictionary in single pass, detecting object keys/values during iteration.

        Args:
            d: Dictionary to serialize.

        Returns:
            Serialized dictionary representation.
        """
        if not d:
            return {}
        
        # Single-pass: serialize and detect objects simultaneously
        items = []
        has_objects = False
        
        for k, v in d.items():
            k_serialized = self._serialize_value(k)
            v_serialized = self._serialize_value(v)
            
            # A key that became any marker dict (object, type, enum, tuple) is
            # not a valid msgpack map key, so it needs the item-list form
            k_is_obj = isinstance(k_serialized, dict)
            v_is_obj = isinstance(v_serialized, dict) and v_serialized.get('__object__')
            
            if k_is_obj or v_is_obj:
                has_objects = True
            
            items.append((k, k_serialized, v_serialized))
        
        if has_objects:
            return {
                '__object_dict__': True,
                'items': [{'key': k_ser, 'value': v_ser} for _, k_ser, v_ser in items]
            }
        else:
            return {k: v_ser for k, _, v_ser in items}
    
    def _version_marker(self) -> dict:
        """Return the schema-version entry for a payload, empty for version 0."""
        version = type(self)._schema_version
        return {'__schema_version__': version} if version else {}

    @classmethod
    def _migrate(cls, data: dict, version: int) -> dict:
        """Update the payload of an older schema version to the current one.

        Called before ``_from_dict`` when the payload's version is below
        ``_schema_version``. ``data`` is the raw payload: nested objects are
        still marker dicts. Override it when you increase ``_schema_version``;
        branch on ``version`` so that every older layout is covered.

        Args:
            data: Attribute payload, without the class and version entries.
            version: Schema version that wrote the payload (0 if none).

        Returns:
            The payload in the current layout.
        """
        return data

    @classmethod
    def _load_object(cls, obj_class: type, value: dict, skip: tuple) -> Any:
        """Check the schema version of one payload, migrate it, and rebuild it."""
        version = value.get('__schema_version__', 0)
        current = obj_class._schema_version
        if version > current:
            raise SchemaVersionError(
                f"Serialized {_class_path(obj_class)} has schema version {version}, "
                f"but the installed class reads up to version {current}."
            )
        obj_data = {k: v for k, v in value.items() if k not in skip}
        if version < current:
            obj_data = obj_class._migrate(obj_data, version)
        return obj_class._from_dict(obj_data)

    def _to_dict(self) -> dict:
        """
        Convert object to dictionary for serialization.
        Override this in subclasses to customize serialization behavior.
        Single-pass implementation for efficiency.

        Subclasses may define ``_serializer_exclude`` as a set of attribute
        names to skip during serialization (e.g. transient caches holding
        objects msgpack cannot encode, such as a cached ``pd.DatetimeIndex``).

        Returns:
            Dictionary representation of the object.
        """
        exclude = getattr(self, '_serializer_exclude', None) or set()
        result = {}
        for key, value in self.__dict__.items():
            # Skip _parent - PropagationMixin rebuilds it via _from_dict
            if key == '_parent':
                continue
            # Skip attributes explicitly excluded by subclasses (transient caches)
            if key in exclude:
                continue
            # Skip non-serializable callables (a class is kept as a reference)
            if callable(value) and not hasattr(value, '_to_dict') and not isinstance(value, type):
                continue
            result[key] = self._serialize_value(value)
        return result
    
    @classmethod
    def deserialize(cls: type[T], data: bytes) -> T:
        """
        Deserialize byte data into an object.
        Automatically detects and decompresses if needed.
        Supports both LZ4 (new) and zlib (legacy) compression.

        Args:
            data: The byte data to deserialize.

        Returns:
            Instance of the class.
        """
        # Check compression marker and decompress accordingly
        marker = data[0:1]
        if marker == cls._MARKER_LZ4:
            data = lz4.frame.decompress(data[1:])
        elif marker == cls._MARKER_ZLIB:
            # Backward compatibility with zlib-compressed data
            data = zlib.decompress(data[1:])
        else:
            data = data[1:]
        
        obj_dict = msgpack.unpackb(data, raw=False)
        
        # Use stored class information if available
        if '_class' in obj_dict:
            actual_cls = _get_serializable_class(obj_dict['_class'])
            return cls._load_object(actual_cls, obj_dict, ('_class', '__schema_version__'))
        else:
            # Fallback for backward compatibility
            return cls._from_dict(obj_dict)

    @staticmethod
    def _set_items(value: dict, marker: str) -> list:
        """Items of a set payload: ``{marker: True, 'items': [...]}``, or the
        list-valued ``{marker: [...]}`` form written by pre-release builds."""
        if value[marker] is True:
            return value['items']
        return value[marker]

    @classmethod
    def _deserialize_value(cls, value: Any) -> Any:
        """
        Recursively deserialize a value, handling nested structures.
        Optimized with cached module lookups.

        Args:
            value: The value to deserialize.

        Returns:
            The deserialized object.
        """
        # Fast path for non-dict/list types
        value_type = type(value)
        
        if value_type is dict:
            # Check special markers in priority order (most common first)
            if '__object__' in value:
                # Reconstruct regular object using cached class lookup
                obj_class = _get_serializable_class(value['_class'])
                return cls._load_object(
                    obj_class, value, ('__object__', '_class', '__schema_version__')
                )
            elif '__type__' in value:
                return _get_class(value['__type__'])
            elif '__datetime__' in value:
                return datetime.fromisoformat(value['__datetime__'])
            elif '__timedelta__' in value:
                return timedelta(seconds=value['__timedelta__'])
            elif '__enum__' in value:
                # Reconstruct enum using cached class lookup
                enum_class = _get_enum_class(value['class'])
                return enum_class(value['value'])
            elif '__set__' in value:
                return {cls._deserialize_value(item) for item in cls._set_items(value, '__set__')}
            elif '__frozenset__' in value:
                return frozenset(
                    cls._deserialize_value(item) for item in cls._set_items(value, '__frozenset__')
                )
            elif '__tuple__' in value:
                # Recursively reconstruct tuple items
                return tuple(cls._deserialize_value(item) for item in value['items'])
            elif '__dataframe__' in value:
                import pandas as pd
                if value.get('__multiindex__'):
                    index = pd.MultiIndex.from_arrays(
                        [np.array(lvl) for lvl in value['index_values']],
                        names=value.get('index_names'),
                    )
                    # Reconstruct using codes if needed for proper ordering
                    if 'index_codes' in value:
                        index = pd.MultiIndex(
                            levels=[np.array(lvl) for lvl in value['index_values']],
                            codes=value['index_codes'],
                            names=value.get('index_names'),
                        )
                else:
                    index = pd.Index(
                        np.array(value['index_values']),
                        name=value.get('index_name'),
                    )
                data = {col: np.array(arr) for col, arr in value['data'].items()}
                return pd.DataFrame(data, index=index, columns=value['columns'])
            elif '__object_dict__' in value:
                # Reconstruct dictionary with object keys or values
                return {
                    cls._deserialize_value(item['key']): cls._deserialize_value(item['value'])
                    for item in value['items']
                }
            else:
                # Recursively deserialize regular dict values
                return {k: cls._deserialize_value(v) for k, v in value.items()}
        elif value_type is list:
            # Recursively deserialize list items
            return [cls._deserialize_value(item) for item in value]
        else:
            return value
    
    @classmethod
    def _from_dict(cls: type[T], data: dict) -> T:
        """
        Reconstruct object from dictionary.
        Override in subclasses for custom deserialization.

        Args:
            data: Dictionary representation to reconstruct from.

        Returns:
            Reconstructed object instance.
        """
        obj = cls.__new__(cls)
        reconstructed = {}
        for key, value in data.items():
            reconstructed[key] = cls._deserialize_value(value)
        obj.__dict__.update(reconstructed)
        return obj
        
    @classmethod
    def from_database(
        cls: type[T], name: str, table_name: str = None, *, client: Any = None
    ) -> T:
        """
        Pull object from the database by name.

        Subclasses must define a '_table_name' class variable (str or list of str)
        unless table_name is explicitly provided. The tables are tried in order.

        Each table's backend comes from the data-backend registry
        (``steer_core.Data.register_data_backend``), and its mode from
        ``steer_core.Data.is_development``: the domain's own environment
        variable when it has one that is set, ``OPENCELL_ENV`` otherwise. A
        table nobody registered is read as OpenCell's.

        - ``development`` (default) — the local SQLite database through the
          ``DataManager`` of the domain's ``sqlite_module``
          (``steer_opencell_data.DataManager`` for OpenCell). No network calls,
          works offline. Requires that data package installed with its
          ``database.db``. The name is never SQL: ``where`` backends bind it as
          a parameter, ``condition`` backends double its single quotes.
        - ``production`` — the REST API, with ``client`` if given, else the
          client bound by ``steer_core.Data.use_client``, else a new anonymous
          ``steer_core.Data.DataManager`` (which needs the ``API_URL`` env var
          and sends the legacy class-level token, if one was set).

        Args:
            name: Name of the object to retrieve.
            table_name: Specific table to search. If provided, '_table_name' is not required.
                If None, uses class's _table_name.
            client: The REST client for production reads, e.g. a per-request
                ``DataManager(jwt_token=token)``. Ignored in development.

        Returns:
            Instance of the class.

        Raises:
            NotImplementedError: If the subclass doesn't define '_table_name' and table_name is not provided.
            ValueError: If the object name is not found in any of the tables.
            ImportError: In development, if the data package is not installed.
        """
        # Get list of tables to search
        if table_name:
            tables_to_search = [table_name]
        else:
            if not hasattr(cls, '_table_name'):
                raise NotImplementedError(
                    f"{cls.__name__} must define a '_table_name' class variable "
                    "or provide 'table_name' argument"
                )

            if isinstance(cls._table_name, (list, tuple)):
                tables_to_search = cls._table_name
            else:
                tables_to_search = [cls._table_name]

        from steer_core.Data import current_client, is_development
        from steer_core.Data.DataManager import NotFoundError
        from steer_core.Data.registry import OPENCELL_SQLITE_MODULE, backend_for_table

        sources: dict = {}  # one manager per call for each source used
        opened: list = []  # the local managers, closed on the way out

        def source(table: str) -> tuple:
            """``(manager, lookup)`` for ``table``; ``lookup`` is None for REST."""
            backend = backend_for_table(table)
            # Only a domain with its own variable asks about its domain; every
            # other table reads OPENCELL_ENV through the same call as before.
            if backend is not None and backend.env_var:
                development = is_development(backend.domain)
            else:
                development = is_development()

            if not development:
                if ("rest",) not in sources:
                    rest = client if client is not None else current_client()
                    if rest is None:
                        from steer_core.Data.DataManager import DataManager

                        rest = DataManager()
                    sources[("rest",)] = rest
                return sources[("rest",)], None

            module_path = (
                backend.sqlite_module if backend is not None else OPENCELL_SQLITE_MODULE
            )
            if ("sqlite", module_path) not in sources:
                manager = _open_local_manager(module_path, backend)
                opened.append(manager)
                sources[("sqlite", module_path)] = manager
            lookup = backend.sqlite_lookup if backend is not None else "condition"
            return sources[("sqlite", module_path)], lookup

        try:
            # In production one GET per table finds the item (404 = not there).
            # A local "condition" read lists the names first, as it always has.
            for table in tables_to_search:
                database, lookup = source(table)
                if lookup is None:
                    try:
                        # The name as text, as 0.2.27's "name = '{name}'" had it.
                        item = database.get_item(table, str(name))
                    except NotFoundError:
                        continue
                    serialized_bytes = item["object"]
                elif lookup == "where":
                    data = database.get_data(table, where={"name": name})
                    if data is None or data.empty:
                        continue
                    serialized_bytes = data["object"].iloc[0]
                else:
                    available = database.get_unique_values(table, "name")
                    if name not in available:
                        continue
                    quoted = str(name).replace("'", "''")
                    data = database.get_data(table, condition=f"name = '{quoted}'")
                    serialized_bytes = data["object"].iloc[0]
                return cls.deserialize(serialized_bytes)

            # Not found — build a helpful error message
            all_available = []
            for table in tables_to_search:
                database, _ = source(table)
                all_available.extend(database.get_unique_values(table, "name"))

            raise ValueError(
                f"'{name}' not found in tables {tables_to_search}. "
                f"Available: {all_available}"
            )
        finally:
            for manager in opened:
                _close_local_manager(manager)


