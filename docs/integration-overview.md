# Rebase Platform with energdb and timedb

- How structure flows from energydb into timedb series
- How platform adds multi-tenancy on top
- How reads and writes work

---

## The three layers

```
PlatformClient              ← multi-tenancy, auth, org-scoped I/O
  │
  ├── EnergyDataClient      ← asset hierarchy, declarative apply, series linking
  │     │
  │     └── TimeDataClient  ← series registry, ClickHouse read/write, connection pool
  │
  └── SQLAlchemy Engine     ← cross-schema ORM reads
```

**Delegation, not inheritance.**

- Original prototype subclassed TimeDataClient - moved away from this
- energydb *uses* timedb as a service, doesn't extend it - calls `td.create_series()` and `td.connection()` internally but never exposes timedb methods to its own users
- With inheritance, `edb.read()` would ambiguously call timedb's read - confusing since energydb deals with assets, not raw series
- PlatformClient holds `self.td` and `self.edb` as peers, no deep inheritance chain

```python
class PlatformClient:
    def __init__(self, pg_url, ch_url):
        self.td  = TimeDataClient(pg_conninfo=pg_url, ch_url=ch_url)
        self.edb = EnergyDataClient(td=self.td)
        self.engine = create_engine(sa_url)
```

- One connection pool, shared across all layers
- Writes to `timedb`, `energydb`, and `platform` schemas happen in one Postgres transaction

### Who does what

| Concern | Owner | Details |
|---------|-------|---------|
| Asset structure + lifecycle | **EnergyDataClient** | Declarative apply (diff + execution), hierarchy queries, series linking |
| Multi-tenant routing + series resolution | **PlatformClient** | Org-scoping, maps `(site, asset, role)` → `series_id` via cross-schema SQL, org-portfolio linking |
| Time series data I/O | **TimeDataClient** | Series registry, ClickHouse bulk read/write |

---

## How they connect in Postgres

- Three schemas, one database
- Each package owns its schema
- They reference each other via foreign keys without import coupling

```
PostgreSQL
├── timedb.series              ← series_id, name, unit, labels, retention
├── energydb.collection        ← portfolios + sites (self-referential parent_id)
├── energydb.asset             ← wind turbines, PV systems, etc. (properties as JSONB)
├── energydb.asset_series      ← links asset → timedb.series by role
├── energydb.collection_series ← links collection → timedb.series by role
└── platform.org_portfolio     ← THE SECURITY BOUNDARY (org_id ↔ collection_id)
```

The join chain - doubles as the security boundary:

```
platform.org_portfolio → energydb.collection (portfolio)
  → energydb.collection (site) → energydb.asset
    → energydb.asset_series → timedb.series → ClickHouse
```

- `_resolve_series()` runs this as a single SQL query
- If a series doesn't trace back to your org, it doesn't exist

---

## Unified migrations

- Three packages define SQLAlchemy models independently
- Platform's `alembic/env.py` imports all three metadata bases:

```python
target_metadata = [
    TimeDBBase.metadata,      # timedb schema
    EnergyDBBase.metadata,    # energydb schema
    PlatformBase.metadata,    # platform schema
]
```

- One Alembic config generates migrations for all schemas
- `alembic upgrade head` creates/migrates everything in one command
- Packages reference each other's tables via proxy stubs (minimal FK-only declarations) - Alembic skips these during generation so there's no duplicate DDL
- This also enables Neon branching per PR - one branch snapshots all three schemas, so migrations and tests run against the full stack

---

## Declarative series apply

Why not imperative save loops:
- Ordering matters - create portfolio before site before asset before series
- Partial failures leave orphans
- Running it twice throws duplicate errors

Declarative approach:
- Declare the desired state, the engine diffs against the DB
- Idempotent - run it again, nothing happens
- One transaction across all three schemas

```python
config = {
    "portfolios": [
        PortfolioConfig(
            portfolio=Portfolio(name="Nordic"),
            sites=[SiteConfig(
                site=Site(name="Valhalla", latitude=57.7, longitude=11.9),
                assets=[AssetConfig(
                    asset=WindTurbine(name="T1", capacity=3.5),
                    series=[
                        Series(role="forecast", metric="power", unit="MW", overlapping=True),
                        Series(role="actual", metric="power", unit="MW"),
                    ],
                )],
            )],
        ),
    ],
}

plan = pc.apply_org_structure(org_id, config, dry_run=True)  # preview
plan = pc.apply_org_structure(org_id, config)                 # execute (idempotent)
```

- Deletions require `allow_delete=True`
- Domain models (`WindTurbine`, `Portfolio`, etc.) are pure dataclasses from EnergyDataModel - no DB awareness
- Config wrappers (`AssetConfig`, `SiteConfig`) bridge them to the storage layer

---

## Data I/O

```python
# Write
results = pc.write(org_id, df, role="forecast", unit="MW")
# df has columns: site, asset, valid_time, value

# Read
result = pc.read(org_id, manifest, role="forecast")
# manifest has columns: site, asset
```

**How writes work internally:**
1. Broadcast defaults (`role` onto every row, infer portfolio)
2. Extract unique `(portfolio, site, asset, role)` combos
3. `_resolve_series()` joins across all three schemas, scoped to `org_id` - returns `series_id` per combo
4. Polars join stamps each row with `series_id`, drops human-readable columns
5. Hands off to `td.write(series_col="series_id")` - timedb bulk-inserts into ClickHouse

**How reads work:** same but reversed:
- Resolve manifest to `series_id`s
- timedb fetches raw data
- Platform joins human-readable columns back onto the result

**Platform translates names → IDs on the way in, IDs → names on the way out.** EnergyDB set up the structure, but it's not in the read/write data path.

Fluent API for notebooks:

```python
pc.org("rebase-energy").site("Valhalla").asset("T1").read(role="forecast")
pc.org("rebase-energy").portfolio("Nordic").read(role="forecast")
```

---

## Supported asset types

All EnergyDataModel types:
- **Wind:** `WindTurbine`, `WindFarm`, `WindPowerArea`
- **Solar:** `PVSystem`, `SolarPowerArea`
- **Storage:** `Battery`
- **Hydro:** `HydroPowerPlant`, `HydroTurbine`, `Reservoir`
- **Thermal:** `HeatPump`
- **Building:** `House`, `Building`
- **Grid:** `Bus`, `Carrier`, `Transformer`, `Network`, etc.
- **Collections:** `Portfolio`, `Site`, `EnergyCommunity`

Asset-specific properties stored as JSONB in `energydb.asset.properties`.

---

## REST API

- PlatformClient talks directly to Postgres + ClickHouse - fine for internal use and notebooks
- External clients and workflows shouldn't have DB credentials
- REST API wraps PlatformClient behind FastAPI with API key auth
- Each key tied to an org - every request automatically scoped
- Enables customer programmatic access: API key + client library, no direct DB access
