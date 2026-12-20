# steer-core

[![Tests](https://github.com/stanford-developers/steer-core/actions/workflows/tests.yml/badge.svg)](https://github.com/stanford-developers/steer-core/actions/workflows/tests.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Documentation](https://img.shields.io/badge/docs-GitHub%20Pages-blue)](https://stanford-developers.github.io/steer-core/)

Base utilities for the STEER / OpenCell platform: the mixin framework (validation, serialization, plotting, geometry, change propagation), shared constants, recalculation decorators, and the DataManager REST API client. Every domain class in the STEER ecosystem — materials, electrodes, cells — is built by composing the mixins in this package.

---

## Table of Contents

- [Install](#install)
- [Quick Start](#quick-start)
- [Mixins](#mixins)
  - [ValidationMixin](#validationmixin)
  - [SerializerMixin](#serializermixin)
  - [DunderMixin](#dundermixin)
  - [PropagationMixin](#propagationmixin)
  - [PlotterMixin](#plottermixin)
  - [CoordinateMixin](#coordinatemixin)
  - [ColorMixin](#colormixin)
  - [DataMixin](#datamixin)
  - [DatumMixin](#datummixin)
  - [DateTimeMixin](#datetimemixin)
  - [ThermodynamicsMixin](#thermodynamicsmixin)
- [Constants](#constants)
- [Decorators](#decorators)
- [Environment Variables](#environment-variables)
- [Development vs Production Mode](#development-vs-production-mode)
- [DataManager REST Client](#datamanager-rest-client)
- [Data Backends, Per-Request Clients and Revisions](#data-backends-per-request-clients-and-revisions)
  - [Registering a data backend](#registering-a-data-backend)
  - [Binding a per-request client](#binding-a-per-request-client)
  - [Revisions](#revisions)
- [STEER Ecosystem](#steer-ecosystem)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [Citation](#citation)
- [License](#license)

---

## Install

```bash
pip install steer-core
```

Or from source:

```bash
git clone https://github.com/stanford-developers/steer-core.git
cd steer-core
pip install -e .
```

Requires **Python >= 3.10**.

---

## Quick Start

Domain classes are built by composing mixins:

```python
from steer_core import ValidationMixin, SerializerMixin, DunderMixin

class MyComponent(ValidationMixin, SerializerMixin, DunderMixin):
    def __init__(self, name: str, mass: float):
        self.validate_string(name, "name")
        self.validate_positive_float(mass, "mass")
        self._name = name
        self._mass = mass

    @property
    def name(self) -> str:
        return self._name

    @property
    def mass(self) -> float:
        return self._mass

comp = MyComponent("cathode", 0.5)
data = comp.serialize()                      # bytes (MessagePack + LZ4)
restored = MyComponent.deserialize(data)
assert comp == restored                      # property-aware equality from DunderMixin
```

---

## Mixins

Seven mixins are exported at the top level:

```python
from steer_core import (
    ColorMixin,
    CoordinateMixin,
    DataMixin,
    DunderMixin,
    PlotterMixin,
    SerializerMixin,
    ValidationMixin,
)
```

The rest are imported from their submodules (e.g. `from steer_core.Mixins.Propagation import PropagationMixin`).

### ValidationMixin

Static type and value validators that raise `TypeError`/`ValueError` with consistent messages. Used in every setter across the ecosystem.

```python
from steer_core import ValidationMixin

ValidationMixin.validate_type(value, (int, float), "thickness")
ValidationMixin.validate_positive_float(thickness, "thickness")
ValidationMixin.validate_fraction(porosity, "porosity")          # [0, 1]
ValidationMixin.validate_percentage(efficiency, "efficiency")    # [0, 100]
ValidationMixin.validate_string(name, "name")
ValidationMixin.validate_datum(datum)                            # 3-element numeric tuple
ValidationMixin.validate_pandas_dataframe(df, "data", column_names=["x", "y"])
ValidationMixin.validate_enum_string(mode, ControlMode, "mode")
```

### SerializerMixin

Binary serialization with MessagePack + LZ4 compression, and database loading. Handles nested objects, numpy arrays, pandas DataFrames, `datetime`, `Enum`, and object-keyed dicts.

| Method | What it does |
|--------|-------------|
| `serialize(compress=True)` | Instance → `bytes` |
| `deserialize(data)` (classmethod) | `bytes` → instance (class path stored in payload) |
| `from_database(name, table_name=None, *, client=None)` (classmethod) | Load a named object from its table's data backend (see [Development vs Production Mode](#development-vs-production-mode) and [Data Backends](#data-backends-per-request-clients-and-revisions)) |
| `_to_dict()` / `_from_dict(data)` | Override hooks for custom serialization |

```python
blob = cell.serialize()
restored = Cell.deserialize(blob)

# Requires a _table_name on the subclass:
material = CathodeMaterial.from_database("LFP")
```

### DunderMixin

Property-aware comparison and string representation.

- `__eq__` — deep equality over all public `@property` values (numpy arrays, DataFrames, and nested objects compared correctly; Plotly traces skipped)
- `__str__` / `__repr__` — `ClassName (name)` when the object has a `.name`
- `__hash__` — identity-based, safe for mutable objects

### PropagationMixin

Parent-child change propagation for hierarchical models (cell → assembly → electrode → formulation → material). Lives in `steer_core.Mixins.Propagation`.

| Member | What it does |
|--------|-------------|
| `propagating_setter(attr_name=None, deepcopy=False)` | Setter decorator: manages parent links when a child is assigned |
| `update()` | Re-run the parent's setter for this object (triggers recalculation) |
| `propagate_changes()` | Bubble updates all the way to the root object |
| `batch_updates()` | Context manager: defer recalculation until exit |

```python
from steer_core.Mixins.Propagation import PropagationMixin, propagating_setter

class Electrode(PropagationMixin, ...):
    @property
    def formulation(self):
        return self._formulation

    @formulation.setter
    @propagating_setter()
    def formulation(self, value):
        self._formulation = value

# Change a leaf, recompute the whole tree:
formulation.active_material_fraction = 0.97
formulation.propagate_changes()

# Batch multiple changes with a single recalculation:
with cell.batch_updates():
    cell.diameter = 21
    cell.height = 70
```

### PlotterMixin

Plotly figure builders and shared layout presets used by all STEER visualizations.

- **Layout presets** — `DEFAULT_PALETTE`, `SCATTER_X_AXIS` / `SCATTER_Y_AXIS`, `SCHEMATIC_X/Y/Z_AXIS`, `BOTTOM_LEGEND`
- **Domain helpers** — `create_component_trace()` (filled cross-section traces), `plot_breakdown_sunburst()` (mass/cost roll-ups)
- **Generic plots** — `plot_scatter`, `plot_bar`, `plot_histogram`, `plot_pdf`, `plot_box`, `plot_violin`, `plot_radar`, `plot_correlation_heatmap`, and grouped variants — all return `plotly.graph_objects.Figure`

```python
fig = PlotterMixin.plot_breakdown_sunburst(cell.mass_breakdown, title="Mass", unit="g")
fig.show()
```

### CoordinateMixin

Static 2D/3D geometry utilities built on numpy and shapely.

| Method | What it does |
|--------|-------------|
| `rotate_coordinates(coords, axis, angle, center=None)` | Rotate `(N,2)` or `(N,3)` points about `x`/`y`/`z` |
| `get_area_from_points(x, y)` | Shoelace area (handles NaN-separated segments) |
| `get_radius_of_points(coords)` | Minimum bounding circle |
| `build_square_array` / `build_circle_array` | Boundary point generators |
| `extrude_footprint(x, y, datum, thickness)` | 2D footprint → 3D solid coordinates |
| `get_coordinate_intersection(coords1, coords2)` | Polygon intersection area |
| `order_coordinates_clockwise(df, plane="xy")` | Sort boundary points clockwise |

### ColorMixin

Color conversion and manipulation for Plotly figures: `rgb_tuple_to_hex()`, `get_colorway(color1, color2, n)` (n-step gradients), `adjust_fill_opacity()`, `adjust_trace_opacity()`, `get_color_format()`.

### DataMixin

Numeric data helpers: `enforce_monotonicity(array)` (PCHIP-smoothed monotonic curves, used for voltage-capacity data) and `sum_breakdowns(components, breakdown_type)` (recursive roll-up of `mass` / `cost` breakdown dicts across component trees).

### DatumMixin

Positional datum handling for components placed in 3D space. Stores the datum in meters internally, exposes millimeters through `datum`, `datum_x`, `datum_y`, `datum_z` properties. Lives in `steer_core.Mixins.Datum`.

### DateTimeMixin

Datetime parsing and arithmetic with the STEER standard formats (`YYYY-MM-DD-HH` / `YYYY-MM-DD`): `str_to_datetime()`, `datetime_to_str()`, `shift_years()`, `shift_months()` (calendar-aware), `validate_end_after_start()`. Lives in `steer_core.Mixins.DateTime`.

### ThermodynamicsMixin

Basic thermodynamic relations: `calculate_antoine_pressure(T, A, B, C)`, `calculate_antoine_temperature(P, A, B, C)`, and `calculate_ideal_gas_density(P, T, MW)`. Lives in `steer_core.Mixins.Thermodynamics`.

---

## Constants

Module-level constants shared across the ecosystem:

```python
from steer_core.Constants.Units import MM_TO_M, M_TO_MM, KG_TO_G, J_TO_WH
from steer_core.Constants.Universal import PI, R_GAS, GRAVITY, STANDARD_PRESSURE
from steer_core.Constants.Format import DEFAULT_HOUR_FMT, DEFAULT_DAY_FMT

thickness_m = thickness_mm * MM_TO_M
```

| Module | Contents |
|--------|----------|
| `Constants.Units` | Unit conversion factors — mass (`KG_TO_G`), length (`M_TO_MM`, `UM_TO_M`), time (`H_TO_S`), energy (`J_TO_WH`, `KW_TO_W`), pressure (`BAR_TO_PA`), temperature (`C_TO_K`), currency, and angles. Multiply a source-unit value by the factor to get the target unit. |
| `Constants.Universal` | Physical constants: `PI`, `TWO_PI`, `R_GAS` (8.3145 J/mol/K), `GRAVITY`, `STANDARD_PRESSURE`, `STANDARD_TEMPERATURE` |
| `Constants.Format` | Standard datetime format strings: `DEFAULT_HOUR_FMT` (`%Y-%m-%d-%H`), `DEFAULT_DAY_FMT` (`%Y-%m-%d`) |

---

## Decorators

Setter decorators that trigger recalculation of derived properties after an attribute changes.

```python
from steer_core.Decorators.General import recalculate, calculate_all_properties
from steer_core.Decorators.Coordinates import calculate_coordinates

class Electrode(...):
    @thickness.setter
    @calculate_all_properties        # calls self._calculate_all_properties() after the set
    def thickness(self, value):
        self._thickness = value

    @datum.setter
    @calculate_coordinates           # calls self._calculate_coordinates() after the set
    def datum(self, value):
        self._datum = value
```

| Decorator | Module | Triggers |
|-----------|--------|----------|
| `recalculate(*names, requires=None)` | `Decorators.General` | Factory — calls `self._calculate_<name>()` for each name, optionally gated on attribute predicates |
| `calculate_all_properties` | `Decorators.General` | `_calculate_all_properties()` |
| `calculate_bulk_properties` | `Decorators.General` | `_calculate_bulk_properties()` |
| `calculate_coordinates` | `Decorators.Coordinates` | `_calculate_coordinates()` |
| `calculate_areas` | `Decorators.Coordinates` | `_calculate_coordinates()` + `_calculate_areas()` |
| `calculate_volumes` | `Decorators.Coordinates` | `_calculate_bulk_properties()` + `_calculate_coordinates()` |

---

## Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `OPENCELL_ENV` | No | `development` | `development` = local SQLite, no auth. `production` = REST API + Cognito auth. |
| a domain's `env_var` (e.g. `OPENBESS_ENV`) | No | unset | Selects the mode of that domain's tables only, when set (see [Registering a data backend](#registering-a-data-backend)). Unset or blank: `OPENCELL_ENV` decides. |
| `API_URL` | In production | — | Base URL of the deployed REST API (e.g. `https://api.opencell.example.com/production`) |
| `API_TIMEOUT` | No | `30` | HTTP request timeout in seconds |

## Development vs Production Mode

Controlled by the `OPENCELL_ENV` environment variable, and for a registered domain with its own `env_var` by that variable when it is set. The helper `is_development()` from `steer_core.Data` is the single source of truth — use it anywhere you need to branch on mode.

```python
from steer_core.Data import is_development

if is_development():
    # local SQLite path (OpenCell: OPENCELL_ENV)
else:
    # REST API path

is_development("openbess")  # OPENBESS_ENV when set, else OPENCELL_ENV
```

### Development mode (`OPENCELL_ENV=development` or unset)

- `SerializerMixin.from_database()` uses the local SQLite database of the table's domain: `steer_opencell_data.DataManager` for OpenCell's tables (and any table nobody registered), the registered `sqlite_module` for another domain
- No network calls, works fully offline
- Requires [steer-opencell-data](https://github.com/stanford-developers/steer-opencell-data) (or the domain's data package) installed with `database.db`
- Use this when developing new cells locally before publishing via the CLI migration tool (`steer-opencell-data` CLI)

### Production mode (`OPENCELL_ENV=production`)

- `SerializerMixin.from_database()` uses the REST API via `steer_core.Data.DataManager`: the `client` argument, else the client bound with `use_client()`, else a new anonymous `DataManager()`
- Requires `API_URL` pointing to the deployed Lambda endpoint
- The caller's JWT travels on the client instance (`DataManager(jwt_token=token)`), see [Binding a per-request client](#binding-a-per-request-client)
- Logs API calls and S3 downloads to the `steer_core.DataManager` logger

## DataManager REST Client

`steer_core.Data.DataManager` — drop-in replacement for the SQLite-based DataManager. Same interface, talks to the REST API + S3 instead. `DataManager(jwt_token=token)` sends `token` from that instance only.

### Key methods

| Method | What it does |
|--------|-------------|
| `get_item(table, name)` | One item by name: its fields plus `object` (bytes, downloaded from the presigned URL). Any name works, quotes included. `NotFoundError` on 404 |
| `get_data(table, condition="name='X'")` | Fetch item + download blob from S3 presigned URL |
| `get_data(table)` (no condition) | List items — metadata only, no blob |
| `get_unique_values(table, column)` | List unique values from API |
| `get_table_names()` | List available tables (OpenCell's and every registered domain's) |
| `revisions()` | Anonymous `GET /revisions`: the change markers (see [Revisions](#revisions)) |
| `insert_data(table, df)` | Upload blob to S3 via presigned URL |
| `remove_data(table, condition)` | Soft-delete via API |
| `set_token(token)` | Legacy: a process-wide default JWT for every instance created without one. Scripts only, never per user |

A table is read under `/{route}/{table}`: OpenCell's under `/materials/…` and `/cells/…`, another domain's under `/{domain}/…`.

Domain-specific convenience methods (e.g. `get_cathode_materials()`, `fork_cell()`, `publish_cell()`, `check_name_available()`) live in `OpenCellDataManager` in the [steer-opencell-design](https://github.com/stanford-developers/steer-opencell-design) package, which subclasses this client.

### Exceptions

| Exception | HTTP Status | When |
|-----------|-------------|------|
| `DataManagerError` | — | Base class / missing `API_URL` |
| `APIError` | 5xx | Server error |
| `AuthenticationError` | 401 | Missing or invalid token |
| `ForbiddenError` | 403 | Insufficient permissions |
| `NotFoundError` | 404 | Resource not found |
| `ConflictError` | 409 | Name already taken (fork/publish) |

### Logging

API calls and S3 downloads are logged to the `steer_core.DataManager` logger:

```
[steer_core.DataManager] [API] GET /materials/tape_materials/Kapton -> 200 (164 ms)
[steer_core.DataManager] [S3] Downloaded 0.2 KB in 499 ms
```

---

## Data Backends, Per-Request Clients and Revisions

### Registering a data backend

A *domain* is a family of tables stored and served together: `opencell` (materials and cells), `openbess`, `core-data`. Each domain registers once per process, usually when the package that reads it is imported:

```python
from steer_core.Data import register_data_backend

register_data_backend(
    "openbess",
    tables={"containers", "cell_defaults"},       # any iterable of names (a dict's keys work)
    sqlite_module="steer_openbess_data.DataManager",
    env_var="OPENBESS_ENV",                       # optional: this domain's own mode switch
)
```

| Argument | Meaning |
|----------|---------|
| `tables` | The table names the domain owns. A table belongs to one domain only: registering a table another domain owns raises `ValueError`. |
| `sqlite_module` | The module whose `DataManager` class reads the local SQLite database in development. |
| `sqlite_lookup` | `"where"` (default) when that `get_data` takes `where={"name": ...}` (bound parameters), `"condition"` when it takes `condition="name = '...'"` (SQL text; `from_database` doubles the name's single quotes). |
| `routes` | Optional `{table: prefix}` for tables not served under `/{domain}/{table}`. |
| `env_var` | Optional variable (`development` / `production`) for this domain. Unset or blank: `OPENCELL_ENV` decides. |

Registering is idempotent per domain: registering a domain again replaces that domain only, and registering exactly what is registered is a cheap no-op. Then `Container.from_database("Demo DC container")` reads `containers` from `steer_openbess_data`'s SQLite in development and from `GET /openbess/containers/{name}` in production, and `DataManager().get_data("containers")` lists `/openbess/containers`.

OpenCell keeps its own call: `DataManager.register_tables(material_tables, cell_tables, ...)` (made by steer-opencell-design at import and in every `OpenCellDataManager()`) registers the `opencell` domain with the `/materials` and `/cells` routes, `steer_opencell_data.DataManager` and `condition` lookups. A table nobody registered is treated as OpenCell's, as before.

`backend_for_table(table)`, `backend_for_domain(domain)` and `registered_domains()` read the registry; `unregister_data_backend(domain)` is for tests.

### Binding a per-request client

A server reads for many users at once, so a user's token must travel on a client instance, never on the class:

```python
from steer_core.Data import DataManager, use_client

client = DataManager(jwt_token=token)          # the token stays on this instance
cell = Cell.from_database("My design", client=client)

# or bind it for everything the request does, engine code included:
with use_client(client):
    cell = Cell.from_database("My design")
```

`use_client` binds the client in a `ContextVar`: bindings nest, are restored on exit (also on errors), and are private to the current thread or asyncio task. In production `from_database` reads with the `client` argument, else the bound client (`current_client()`), else a new anonymous `DataManager()`. In development the client is ignored.

**In FastAPI, bind inside the endpoint, or in an `async def` dependency that yields inside the `with use_client(...)` block** (a sync endpoint sees it too, because the threadpool copies the context):

```python
async def data_client(identity=Depends(current_identity)):  # the app's own
    with use_client(DataManager(jwt_token=identity.token)):
        yield
```

Never bind in a sync `yield` dependency: FastAPI runs its setup and teardown in worker threads, each with its own copy of the context, so the endpoint silently reads unbound (anonymously) and the teardown raises `ValueError: <Token ...> was created in a different Context`. A binding does not follow work handed to `ThreadPoolExecutor.submit` or `loop.run_in_executor`, which don't copy the context: bind inside that job, or use `asyncio.to_thread` or `contextvars.copy_context().run`.

`DataManager.set_token(token)` still sets a process-wide default that every instance created without a token sends. It is kept for single-user scripts; never use it for a user's token.

### Revisions

`GET /revisions` (anonymous) answers a short hash per visible item and per table of the reference data:

```json
{"opencell": {"cathode_materials": {"revision": "<16 hex>", "items": {"NMC811": "<16 hex>"}}},
 "openbess": {"containers": {"revision": "...", "items": {}}}}
```

An item's revision changes whenever any of its stored attributes changes; a table's revision changes whenever any of its items does, or one is added or removed. `RevisionTracker` caches that answer so caches can key on it, and every worker notices a production change within `ttl`:

```python
from steer_core.Data import RevisionTracker

revisions = RevisionTracker(ttl=60.0, retry_after=30.0, timeout=5.0)  # one per process

revisions.table("cathode_materials")            # "3f9a…", or None when unknown
revisions.item("cathode_materials", "NMC811")   # one item's revision
revisions.snapshot()                            # a copy of the production domains' revisions
revisions.invalidate()                          # fetch again on the next lookup
```

- It fetches lazily, on the first lookup after the snapshot is `ttl` seconds old, and runs one fetch at a time: lookups made meanwhile answer from the last snapshot.
- **Lookups can block.** The lookup that starts a fetch waits for it: about `timeout` seconds (default 5) per address tried against a hung API, once per `ttl`, and once per `retry_after` while the API keeps failing. Call the lookups from a worker thread (FastAPI sync endpoints run in the threadpool), never on the event loop.
- It never raises. After a failed fetch the last snapshot keeps answering (`None` before the first success), nothing is fetched for `retry_after` seconds, and one warning is logged per streak of failures, without URL query strings.
- `invalidate()` after this process's own write has a caveat: the data API memoizes `/revisions` for about 5 seconds, so the refetch can still get the answer from before the write, and the tracker then keeps it for `ttl`. After a write, also drop the cache entries it affects directly, or call `invalidate()` again once those seconds have passed.
- In development (`is_development(domain)`) it makes no network call: every table and item answers `"dev:<package>@<version>"` for the domain's data package (e.g. `"dev:steer_opencell_data@0.1.17"`), or `"dev"` when it is not installed.
- The default client is an anonymous `DataManager()`; pass `client_factory=` to use another (its `revisions()` takes `timeout=`). `/revisions` is always fetched without a token, and `DataManager.revisions(timeout=5.0)` has its own timeout rather than `API_TIMEOUT`.

---

## STEER Ecosystem

`steer-core` is the foundation of the STEER platform:

| Package | Role |
|---|---|
| **`steer-core`** | **This package.** The mixin framework shared by all STEER packages — validation, serialization, coordinate systems, change propagation, Plotly-based plotting, and database access. |
| [`steer-materials`](https://github.com/stanford-developers/steer-materials) | Base material classes with `from_database()` support, volumetric tracking, and metal subclasses. |
| [`steer-opencell-design`](https://github.com/stanford-developers/steer-opencell-design) | The cell design API that composes materials and components into complete virtual battery cells with cost, mass, and electrochemical calculations. |
| [`steer-opencell-data`](https://github.com/stanford-developers/steer-opencell-data) | The open dataset: local SQLite database of materials, reference cell designs, and commercial cell teardowns, plus the scripts that build it. |

---

## Documentation

Full documentation is available at [stanford-developers.github.io/steer-core](https://stanford-developers.github.io/steer-core/).

## Contributing

Contributions are welcome! Please see [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

## Citation

If you use this software, please cite it using the metadata in [CITATION.cff](CITATION.cff).

## License

steer-core is dual-licensed:

- **Open source** — [GNU Affero General Public License v3.0 or later](https://www.gnu.org/licenses/agpl-3.0) (AGPL-3.0-or-later)
- **Commercial** — A separate commercial license is available for use without AGPL-3.0 copyleft requirements. Contact [nsiemons@stanford.edu](mailto:nsiemons@stanford.edu) for details.

See [LICENSE](LICENSE) for full terms.

Contributions require signing a [Contributor License Agreement](CLA.md).
