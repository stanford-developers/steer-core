# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.28] - 2026-12-20

Data layer v2: a data-backend registry per domain, a REST client whose token
lives on the instance, and revisions (change markers for cached reference data).
Backward compatible: every 0.2.x caller keeps working.

### Security
- **A user's token leaked into other calls.** `DataManager(jwt_token=...)`
  wrote the token to the class attribute `DataManager._token`, and no instance
  kept its own. Every `DataManager` in the process, in every thread, then sent
  the most recent token: later calls meant to be anonymous ran as that user,
  and a client created for one user sent another user's token once a second
  client was created. The token now stays on the instance. A `DataManager()`
  created without a token still sends a token set with `set_token()`, now
  documented as a legacy process-wide default that is not for per-user use.
  The STEER apps set tokens per instance and never passed `jwt_token=`.

### Fixed
- **Names with quotes.** In production, 0.2.27's `from_database("O'Brien")`
  parsed the name out of `"name = 'O'Brien'"` and looked up the item `O`: it
  silently returned that item when one existed, and reported a miss otherwise.
  In development the quote broke the SQL. Both now find `O'Brien`: production
  reads it with `get_item`, which encodes the name and never parses it;
  development binds it as a parameter (`where` backends) or doubles its single
  quotes (OpenCell's `condition` lookup).

### Added
- **Data-backend registry** (`steer_core.Data.registry`, exported from
  `steer_core.Data`). `register_data_backend(domain, *, tables, sqlite_module,
  sqlite_lookup="where", routes=None, env_var=None)` registers a domain such as
  `openbess` or `core-data`: its tables, their REST routes (default
  `/{domain}/{table}`), the module whose `DataManager` reads its local SQLite
  database, and the environment variable that selects its mode. Registering is
  idempotent per domain, leaves other domains alone, and refuses a table that
  another domain owns. Also `DataBackend` (frozen), `backend_for_table`,
  `backend_for_domain`, `registered_domains` and `unregister_data_backend` (for
  tests). Thread-safe.
- `is_development(domain=None)`. A domain whose backend names an `env_var` that
  is set uses that variable; everything else reads `OPENCELL_ENV`, exactly as
  before. `is_development()` with no argument is unchanged.
- `DataManager.get_item(table, name)`: one item by name, as its fields plus
  `object` (the bytes). The name is encoded, never parsed, so names with quotes
  work. Raises `NotFoundError` on a 404.
- `DataManager.revisions(timeout=5.0)`: anonymous `GET /revisions` (no
  `Authorization` header even when the client has a token), returning
  `{domain: {table: {"revision": ..., "items": {name: ...}}}}`. It has its own
  timeout, 5 s by default rather than `API_TIMEOUT`, because a caller waits on
  it inside one of its own requests.
- `use_client(client)` (a context manager) and `current_client()`: a
  per-request client seam on a `ContextVar`. `from_database` reads with the bound
  client in production. In FastAPI, bind inside the endpoint or in an `async`
  dependency, never in a sync `yield` dependency (see its docstring).
- `RevisionTracker(*, client_factory=None, ttl=60.0, retry_after=30.0,
  timeout=5.0, clock=time.monotonic)` with `table()`, `item()`, `snapshot()` and
  `invalidate()`. It fetches lazily once the snapshot is `ttl` old, runs one
  fetch at a time (other callers answer from the last snapshot), never raises,
  keeps the last snapshot and waits `retry_after` after a failure (one warning
  per failure streak, query strings removed), and in development answers
  `"dev:<package>@<version>"` without any network call. The lookup that starts
  a fetch can wait up to about `timeout` seconds, so call lookups from a worker
  thread, never on the event loop.
- `SerializerMixin.from_database(name, table_name=None, *, client=None)`.
- The error classes (`DataManagerError`, `APIError`, `AuthenticationError`,
  `ForbiddenError`, `NotFoundError`, `ConflictError`) are re-exported from
  `steer_core.Data`.

### Changed
- `DataManager.register_tables(...)` (same signature) registers the `opencell`
  domain: material tables route to `/materials`, cell tables to `/cells`,
  development reads go to `steer_opencell_data.DataManager`. It no longer
  replaces whatever another domain registered, and calling it again with the
  same arguments changes nothing. The class-level table sets are still
  assigned. Table names are now validated (letters, digits, `_` and `-`), and a
  table another domain owns is refused with `ValueError`. All OpenCell table
  names pass.
- `_classify_table` answers the table's route from the registry, so
  `get_data` and `get_unique_values` read another domain's table under
  `/{domain}/{table}`. An unknown table raises the same `ValueError`.
  `get_data(table, condition=...)` on such a table returns every stored field.
- The registry is process-wide and takes precedence over a subclass's own
  `_material_tables` / `_cell_tables`: a table registered through
  `register_tables` (on any class) routes the same way for `DataManager` and
  every subclass. 0.2.27 routed by the class's own sets. The class sets still
  route a table the registry does not know. No consumer relies on per-subclass
  routing.
- `get_table_names()` also lists the tables of every registered domain.
- `from_database` resolves each table's backend. In development it reads the
  domain's own SQLite module and closes the manager it opened, in the thread
  that opened it. In production it reads with `get_item`, one GET per table,
  and a non-string name is looked up as its text, as in 0.2.27
  (`from_database(123)` reads the item `"123"`). A table nobody registered
  behaves as before, and the not-found `ValueError` text is unchanged.
- The `AuthenticationError` for a missing token now says to create the client
  with `DataManager(jwt_token=token)` instead of calling `set_token`.

## [0.2.27] - 2026-11-18

### Fixed
- **`SerializerMixin.serialize()` failed on Linux and Windows for datetime
  data.** A DataFrame with a `datetime64` or `timedelta64` column or index, or
  such an array held directly, raised `ValueError: cannot include dtype 'M' in a
  buffer`. It worked on macOS. `msgpack_numpy` reads an array's bytes through
  the buffer protocol everywhere except macOS, where it calls `tobytes()`, and
  numpy does not export datetime arrays as buffers. The serializer now encodes
  those arrays itself, into the map `msgpack_numpy` writes on macOS, so the
  payload is byte for byte what macOS always produced. Reading is unchanged and
  existing payloads still load. Found through steer-financing, whose `CashFlow`
  holds a table with `start_dt` and `end_dt` columns.

## [0.2.26] - 2026-09-29

### Security
- **Remote code execution through msgpack deserialization.** `msgpack_numpy`'s
  decoder calls `pickle.loads` on object-dtype (`kind == 'O'`) numpy arrays, and
  `m.patch()` installs it as the global msgpack `object_hook`. So any
  `msgpack.unpackb` in the process — including deserialization of an untrusted
  payload such as an uploaded `.ocd` design — ran `pickle.loads`, which executes
  arbitrary code, before any class-allowlist check. The patched reader also
  wraps a caller-supplied `object_hook` and runs `decode` first, so a hook
  cannot make unpack safe. Fixed by capturing the unpatched `msgpack.unpackb`
  before `m.patch()` and re-overriding `msgpack.unpackb`/`loads` with a safe
  reader that refuses object-dtype arrays (`UnsafeObjectArrayError`) and
  delegates every other map to the normal decoder. Writing (`packb`) is
  unchanged. No cell design uses object-dtype arrays.
  
## [0.2.25] - 2026-09-29

### Added
- **`SerializerMixin` stores classes as references.** A class value is saved
  as `{'__type__': 'module.Class'}` and resolved through the allowlist;
  previously it became `None` with no error. A class, an enum or a tuple can
  now be a dict key.
- `frozenset` round-trips (`__frozenset__`). Set items are now written in
  sorted order, so equal sets give equal bytes. The 0.2.24 `__set__` payload
  shape is unchanged.
- `register_class_alias(old_path, new_path)` loads old payloads after a class
  moves or is renamed. Aliases may chain; cycles are refused; the allowlist
  check applies to the new path.
- `_schema_version` / `_migrate(data, version)` on serializable classes. A
  payload older than the class is migrated on load; a newer one raises
  `SchemaVersionError`. Version 0 is not written, so existing payloads are
  byte-identical.
- A missing module or class raises `MissingClassError` naming the path.
  Both new errors subclass `ValueError`.

### Changed
- `PropagationMixin` no longer calls `_set_parent` on a class value after a
  load.

## [0.2.24] - 2026-09-18

### Added
- **`SerializerMixin` honours a `_serializer_exclude` hook.** Subclasses may
  declare a set of attribute names to skip during serialization. Without it,
  a transient cache holding an object msgpack cannot encode (e.g. a cached
  `pd.DatetimeIndex`) makes the whole object unserializable —
  `steer_financing.Revenues.time_series_allocation` declares exactly such a
  set and every `serialize()` on it raised
  `TypeError: can not serialize 'DatetimeIndex' object`.
- `SerializerMixin` round-trips `timedelta` (`__timedelta__`) and `set`
  (`__set__`). Both previously fell through to the generic branch and failed.
- `ValidationMixin.validate_not_none(value, name)` — raises `ValueError` when
  a required value is `None`.
- `ValidationMixin.validate_active_mode(current_mode, required_mode, property_name)`
  — raises `RuntimeError` when a property is read in the wrong project mode
  (e.g. reading `nominal_npv` while in `real` mode).
- `Constants.Format.DEFAULT_MONTH_FMT` (`"%Y-%m"`), alongside the existing
  hour and day formats.

### Notes
- These four items existed only on the `tomeliot_dev` branch, which forked
  before `main`'s history was rewritten and was never merged back.
  `steer-financing` was developed against them, so none of its demos ran and
  26 of its serialization tests failed against `main`. All are additive; no
  existing behaviour changes.
- Downstream packages that define their own `SerializerMixin` subclasses must
  still register their root package with `allow_class_roots()` (see 0.2.21) —
  `steer_financing`, `steer_infrastructure`, `steer_opencell_production` and
  `steer_ccus_tea` all currently subclass it outside the default allowlist.

## [0.2.23] - 2026-09-14

### Fixed
- **`ValidationMixin.validate_positive_float` accepted `NaN` and `inf`.** The
  check was `if value < 0`, which both slip past (`nan < 0` is False), so a
  non-finite value passed validation and was committed to whatever property was
  being set — poisoning every quantity derived from it with no exception
  anywhere. Non-finite values now raise `ValueError`. Downstream: any setter
  that reads a cached float and scales it (e.g.
  `_Electrode.reversible_areal_capacity` in `steer-opencell-design`) could
  silently store `nan`.

### Added
- `validate_positive_float(value, name, strictly=False)` takes a `strictly`
  flag, mirroring `validate_positive_int`. With `strictly=True` a value of 0.0
  is rejected, which callers need when zero would brick the property being set
  (a zeroed denominator that can never be scaled back up). The default stays
  non-strict (`>= 0`) because many callers legitimately pass 0.0 — zero
  insulation width, zero gap, zero electrolyte overfill.

## [0.2.22] - 2026-08-18

### Fixed
- **`MMGAL_TO_GAL` / `GAL_TO_MMGAL` were swapped.** 1 MMgal = 1e6 gal, so
  `MMGAL_TO_GAL` is now `1e6` and `GAL_TO_MMGAL` is `1e-6` — each value was off
  by a factor of 1e12. Downstream `steer-ccus-tea` multiplies ethanol plant
  capacities by `Units.MMGAL_TO_GAL`, so those capacities were twelve orders of
  magnitude too small.
- `__version__` had regressed to `0.2.18` in a merge, so the 0.2.20 and 0.2.21
  bumps never reached the published metadata. This release carries the 0.2.20
  performance work and the 0.2.21 deserialization hardening below.

### Changed
- `msgpack` pin bumped from 1.1.1 to 1.2.1.

## [0.2.21] - 2026-08-17

### Security
- **`SerializerMixin.deserialize` no longer resolves arbitrary class paths.**
  Deserialization read `_class` / `__enum__.class` strings out of the payload and
  passed them to `importlib.import_module` + `getattr`; the `__enum__` branch then
  *called* the result with a payload-supplied argument, so a crafted file could
  reach any importable callable (e.g.
  `{"__enum__": true, "class": "os.system", "value": "..."}`). Class resolution is
  now gated by an allowlist of top-level packages (`steer_core`,
  `steer_materials`, `steer_opencell_design`) and the resolved object must be a
  class of the expected kind — a `SerializerMixin` subclass for objects, an `Enum`
  subclass for enums. Rejections raise the new `UnsafeClassPathError` (a
  `ValueError` subclass, so existing `except ValueError` callers are unaffected).
  Anything that loads a `.ocd` file from an untrusted source (uploads in the
  OpenCell apps) should take this release.
- Added `allow_class_roots(*roots)` for downstream packages that serialize their
  own `SerializerMixin` subclasses and need their root permitted.

## [0.2.20] - 2026-08-10

### Changed
- `CoordinateMixin.get_radius_of_points` is ~10-25x faster on dense point
  clouds: inputs above 4096 points are reduced to their outer rim (max-radius
  candidates per angular bin around the centroid) before the shapely
  minimum-bounding-circle call, and the redundant `pd.isna` scan on float
  arrays was removed. Results are identical to sub-micrometre precision for
  star-shaped clouds such as jelly-roll cross-sections.

## [0.2.18] - 2026-06-10

### Changed
- **Breaking:** `OPENCELL_ENV` now defaults to `development` (local SQLite via
  `steer-opencell-data`) instead of `production`. Deployments using the REST
  API must set `OPENCELL_ENV=production` explicitly.
- `from_database()` raises a clear `ImportError` with install instructions when
  `steer-opencell-data` is not installed in development mode.
- Documentation: removed deployment-specific API URL from README; clarified
  that domain-specific DataManager methods live in `steer-opencell-design`.

## [0.2.11] - 2026-03-17

### Added
- `PropagationMixin` for hierarchical update propagation through object trees
- `propagating_setter` decorator for automatic parent-child relationship management
- `DatumMixin` providing standardized datum coordinate properties with mm/m conversion
- `DunderMixin` class-level float property discovery via MRO introspection
- `DateTimeMixin` with `shift_years()` and `shift_months()` supporting leap day handling
- `ColorMixin` with `adjust_fill_opacity()` and color format detection
- `DataManager` REST API client as drop-in replacement for SQLite-based client
- Cell workflow operations: `fork_cell()`, `publish_cell()`, `submit_cell()`, `reject_cell()`
- `batch_updates()` context manager for efficient multi-property updates
- LZ4 compression support in `SerializerMixin` (with zlib backward compatibility)
- Comprehensive `ValidationMixin` with 15+ validation methods
- `CoordinateMixin` with polygon area calculation, coordinate rotation, and circle/square array builders

### Changed
- Serializer compression switched from zlib to LZ4 for faster performance
- `from_database()` production mode now attempts direct fetch instead of list-then-fetch

## [0.1.0] - 2024-01-01

### Added
- Initial release with core mixins, constants, and decorators
