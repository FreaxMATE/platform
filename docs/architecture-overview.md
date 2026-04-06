# Platform based on energydb and timedb

## Summary


1. **Composition over inheritance.** Three independent packages — `timedb`, `energydb`, `platform` — snap together like building blocks. Each can be developed, tested, and deployed independently.

2. **Right tool for the job.** PostgreSQL handles structure (who owns what, how assets relate). ClickHouse handles volume (millions of time series values with sub-second queries). A single `series_id` integer bridges the two.

3. **Declarative over imperative.** Asset structures are declared as desired state and reconciled against the database — like Terraform for energy portfolios. Data I/O uses a manifest pattern for bulk operations instead of per-series API calls.

---

## System Topology & Dependency Graph

### The Layer Cake

```
┌─────────────────────────────────────────────────────────────────────┐
│                        PlatformClient                               │
│        Multi-tenancy · Auth · REST API · Org-scoped I/O             │
│                                                                     │
│   ┌─────────────────────────────────────────────────────────────┐   │
│   │                    EnergyDataClient                         │   │
│   │     Asset hierarchy · Declarative apply() · Series linking  │   │
│   │                                                             │   │
│   │   ┌─────────────────────────────────────────────────────┐   │   │
│   │   │                  TimeDataClient                     │   │   │
│   │   │     Series registry · ClickHouse read/write         │   │   │
│   │   │     Connection pool owner                           │   │   │
│   │   └─────────────────────────────────────────────────────┘   │   │
│   └─────────────────────────────────────────────────────────────┘   │
│                                                                     │
│   SQLAlchemy Engine ─── read-only cross-domain ORM queries          │
└─────────────────────────────────────────────────────────────────────┘

       │                    │                        │
       ▼                    ▼                        ▼
┌─────────────┐   ┌──────────────────┐   ┌──────────────────┐
│  PostgreSQL  │   │    ClickHouse    │   │  Data Models     │
│  (Neon)      │   │                  │   │  (pure Python)   │
│              │   │  flat            │   │                  │
│  timedb.*    │   │  overlapping_*   │   │  EnergyDataModel │
│  energydb.*  │   │  runs_table      │   │  TimeDataModel   │
│  platform.*  │   │                  │   │                  │
└─────────────┘   └──────────────────┘   └──────────────────┘
```

### Composition, Not Inheritance

We abandoned class inheritance because it creates tight coupling and makes packages impossible to use independently. Instead:

```python
class PlatformClient:
    def __init__(self, pg_url, ch_url):
        self.td  = TimeDataClient(pg_conninfo=pg_url, ch_url=ch_url)   # owns the pool
        self.edb = EnergyDataClient(td=self.td)                         # borrows the pool
        self.engine = create_engine(sa_url)                              # ORM reads only
```

**Why this matters:**
- `timedb` can be used standalone for pure time series workloads — no energy domain required.
- `energydb` can be used without multi-tenancy — useful for single-tenant deployments or testing.
- Data models (`EnergyDataModel`, `TimeDataModel`) are pure Python with zero database dependencies — safe for notebooks, frontends, or serialization.

### The Dependency DAG

```
platform ──▶ energydb ──▶ timedb ──▶ timedatamodel
                 │                        ▲
                 ▼                        │
          energydatamodel ────────────────┘
```

- `timedb` depends on `timedatamodel` (the TimeSeries container, DataShape enums)
- `energydb` depends on `timedb` (series registry, ClickHouse I/O) and `energydatamodel` (WindTurbine, PVSystem, Portfolio, Site)
- `energydatamodel` depends on `timedatamodel` (shared time series primitives)
- `platform` depends on `energydb` and `timedb`

Data model packages (`energydatamodel`, `timedatamodel`) are pure Python with zero database dependencies — safe for notebooks, frontends, or serialization. Strictly unidirectional: no package ever imports from a downstream consumer.

---

## The Data Storage Strategy

### PostgreSQL Schema Layout

Three schemas, one per package. Each schema is an isolated namespace — no table name collisions, clean ownership boundaries.

```
PostgreSQL
├── timedb
│   └── series           ← series_id, name, unit, labels (JSONB), overlapping, retention
│
├── energydb
│   ├── collection       ← portfolio/site hierarchy (self-referential parent_id)
│   ├── asset            ← wind turbines, PV systems, batteries (properties JSONB)
│   ├── asset_series     ← links asset → timedb.series by role
│   └── collection_series← links collection → timedb.series by role
│
└── platform
    ├── organization     ← tenant entity
    ├── user             ← platform users
    ├── org_member       ← user-org membership + role
    ├── api_key          ← SHA-256 hashed API keys with expiration
    └── org_portfolio    ← THE SECURITY BOUNDARY (org_id ↔ collection_id)
```

**The join chain that makes everything work:**
```
platform.org_portfolio (org scoping)
  → energydb.collection (portfolio)
    → energydb.collection (site, via parent_id)
      → energydb.asset
        → energydb.asset_series (role filter)
          → timedb.series (series_id)
            → ClickHouse table
```

Every data operation traverses this chain. If a series doesn't trace back to your org, it doesn't exist to you.

### ClickHouse Table Architecture

```
ClickHouse
├── runs_table              ← run provenance (ReplacingMergeTree, idempotent inserts)
├── flat                    ← immutable facts: actuals, measurements (no TTL)
├── overlapping_short       ← versioned forecasts, 6-month retention
├── overlapping_medium      ← versioned forecasts, 3-year retention (default)
└── overlapping_long        ← versioned forecasts, 5-year retention
```

### Connection Architecture

```
PlatformClient
  │
  ├── psycopg ConnectionPool (min=2, max=10)     ← ALL writes go here
  │     owned by TimeDataClient                      single pool, shared across layers
  │     used by EnergyDataClient (borrows via td.connection())
  │     search_path = "timedb, public"
  │
  ├── SQLAlchemy Engine (postgresql+psycopg)      ← reads only
  │     used by PlatformClient for cross-domain ORM queries
  │     resolves org → portfolio → site → asset → series_id
  │
  └── ClickHouse Client (clickhouse_connect)      ← values I/O
        owned by TimeDataClient
        Arrow-based bulk insert/query
```

**Why a single write pool?** All structural writes (creating a collection in `energydb`, a series in `timedb`, a link in `energydb.asset_series`) must happen in one Postgres transaction. A shared pool means one connection, one transaction, one commit-or-rollback. No distributed transaction coordinator, no split-brain failures.

**Why a separate read engine?** SQLAlchemy's ORM is excellent for complex cross-schema joins (resolving an org's series). But ORM sessions are stateful and don't compose well with raw psycopg transactions. Keeping reads and writes on separate paths eliminates contention.

---

## Schema Management & CI/CD

### The Problem

Three packages, three schemas, three sets of SQLAlchemy models — but they reference each other's tables via foreign keys. How do you:
1. Run `create_all()` without import coupling?
2. Generate Alembic migrations that cover all three schemas?
3. Avoid duplicate `CREATE TABLE` statements for tables referenced across schemas?

### Solution: Proxy Tables + Unified Alembic

**Proxy tables** solve cross-schema FK resolution. Each dependent package registers a minimal stub of the tables it references:

```python
# In energydb/models.py — needs FK to timedb.series
sa.Table("series", Base.metadata,
    sa.Column("series_id", sa.BigInteger, primary_key=True),
    schema="timedb",
)
# Now sa.ForeignKey("timedb.series.series_id") resolves ✓

# In platform/models.py — needs FK to energydb.collection
sa.Table("collection", Base.metadata,
    sa.Column("collection_id", sa.BigInteger, primary_key=True),
    schema="energydb",
)
# Now sa.ForeignKey("energydb.collection.collection_id") resolves ✓
```

**No import coupling.** energydb doesn't import `timedb.models`. It just declares "a table called `series` exists in schema `timedb` with this PK." SQLAlchemy is satisfied; the real table is created by the owning package.

### Unified Alembic Migration

The platform monorepo manages a single `alembic/env.py` that imports all three `MetaData` bases:

```python
target_metadata = [
    TimeDBBase.metadata,      # timedb schema
    EnergyDBBase.metadata,    # energydb schema
    PlatformBase.metadata,    # platform schema
]
```

**The deduplication hook** prevents proxy tables from generating duplicate DDL:

```python
_SCHEMA_OWNERS = {
    "timedb": TimeDBBase.metadata,
    "energydb": EnergyDBBase.metadata,
    "platform": PlatformBase.metadata,
}

def include_object(object, name, type_, reflected, compare_to):
    if type_ == "table" and hasattr(object, "schema") and object.schema:
        owner = _SCHEMA_OWNERS.get(object.schema)
        if owner is not None and object.metadata is not owner:
            return False  # skip proxy tables
    return True
```

Logic: if a table's schema has a known owner, and the table's metadata isn't that owner, it's a proxy — skip it.

### The CI/CD Win

```
One command to rule them all:

  $ alembic upgrade head

Creates/migrates: timedb.series, energydb.collection, energydb.asset,
  energydb.asset_series, energydb.collection_series, platform.organization,
  platform.user, platform.org_member, platform.api_key, platform.org_portfolio
```

**Neon database branching for PRs:**

```
main branch ──── Neon production database
                    │
PR #42 ─────── Neon branch (copy-on-write snapshot)
                    │
                    ├── alembic upgrade head (tests new migration)
                    ├── pytest (runs against branched DB)
                    └── merge → branch deleted
```

This enables **Trunk Based Development**: every PR gets a full database copy in seconds (Neon's branching is copy-on-write), migrations are tested against real schema, and there's zero risk to production. No staging environment, no migration drift.

---

## The Declarative Engine

### Before: Imperative Save Loops

```python
# The old way — fragile, order-dependent, no rollback
portfolio = create_portfolio("Nordic")
site = create_site("Valhalla", portfolio_id=portfolio.id)
turbine = create_asset("T1", "WindTurbine", site_id=site.id)
series = create_series("power", "MW", asset_id=turbine.id, role="forecast")
# What if create_series fails? site and turbine are orphaned.
# Run it twice? DuplicateError.
```

### After: Declarative Apply

```python
# The new way — idempotent, atomic, diffable
config = {
    "portfolios": [
        PortfolioConfig(
            portfolio=Portfolio(name="Nordic"),
            sites=[
                SiteConfig(
                    site=Site(name="Valhalla", latitude=57.7, longitude=11.9),
                    assets=[
                        AssetConfig(
                            asset=WindTurbine(name="T1", capacity=3.5),
                            series=[
                                Series(role="forecast", metric="power", unit="MW", overlapping=True),
                                Series(role="actual", metric="power", unit="MW"),
                            ],
                        ),
                    ],
                ),
            ],
        ),
    ],
}

plan = pc.apply_org_structure(org_id, config, dry_run=True)  # preview
plan = pc.apply_org_structure(org_id, config)                 # execute
plan = pc.apply_org_structure(org_id, config)                 # no-op (idempotent)
```


**Safety by default:** Deletions require `allow_delete=True`. Without it, the engine is additive-only — it will create new entities but never remove existing ones. This prevents accidental data loss when a config is incomplete.

**Config wrappers exist because domain models are pure.** `WindTurbine`, `Portfolio`, `Site` are dataclasses from `EnergyDataModel` with no database awareness. `AssetConfig` wraps a domain model with `Series` descriptors, bridging the domain layer to the storage layer without polluting either.

---

## Data I/O Patterns

### The Manifest Pattern

Traditional time series APIs require one call per series. At scale (thousands of wind turbines, each with forecast + actual series), this becomes an N+1 bottleneck.

The manifest pattern inverts this: **one call, many series.**

### Writing Data

```python
# One DataFrame, multiple assets, one call
df = pd.DataFrame({
    "site":       ["Valhalla"] * 48,
    "asset":      ["T1"] * 24 + ["T2"] * 24,
    "valid_time": hours * 2,
    "value":      forecasts,
})

results = pc.write(org_id, df, role="forecast", unit="MW")
# Returns: List[InsertResult] — one per (series_id, run_id) pair
```

**What happens under the hood:**

```
User DataFrame                     PlatformClient                timedb
┌──────────────────────┐
│ site  asset  valid_   │    1. _apply_routing_defaults()
│              time val │       broadcast role, infer portfolio
│ Valh  T1     14:00 2. │
│ Valh  T1     15:00 1. │    2. _resolve_series()
│ Valh  T2     14:00 2. │       SQL join → series_ids
│ ...                   │       Polars join → stamp each row
└──────────────────────┘
            │
            ▼
┌──────────────────────┐
│ series_id valid_time  │    3. td.write(series_col="series_id")
│           value       │       partition by target table
│ 7    14:00  2.1       │       convert to Arrow
│ 7    15:00  1.8       │       bulk insert to ClickHouse
│ 9    14:00  2.3       │
│ ...                   │
└──────────────────────┘
```

**Routing modes:**
- **Platform columns** (`site`, `asset`, `role`): PlatformClient resolves to `series_id` via SQL, then delegates to `td.write(series_col=...)`.
- **Name + labels** (`name_col`, `label_cols`): TimeDataClient resolves via the series registry. Used when working with timedb directly.
- **Direct IDs** (`series_col`): Bypass resolution entirely. Fastest path.

**Run tracking:** Each `write()` call generates a `run_id` (UUIDv7) and records provenance metadata in `runs_table`. The `run_cols` parameter splits a single write into multiple logical runs based on column values — useful for ingesting data from multiple model versions in one DataFrame.

### Reading Data

```python
# Manifest: which series to read
manifest = pd.DataFrame({
    "site":  ["Valhalla", "Valhalla", "Gotland"],
    "asset": ["T1",       "T2",       "PV1"],
})

# Read latest forecasts
result = pc.read(org_id, manifest, role="forecast")

# Read all forecast versions
result = pc.read(org_id, manifest, role="forecast", overlapping=True)

# Read with time range
result = pc.read(org_id, manifest, role="forecast",
                 start_valid=start, end_valid=end)
```

**Result format:** Polars DataFrame in long/tidy format with platform columns joined back:

```
┌───────────┬──────────┬───────┬──────────┬────────────┬──────┬───────────┬────────────────────┬───────┐
│ portfolio │ site     │ asset │ role     │ asset_type │ unit │ series_id │ valid_time         │ value │
│ str       │ str      │ str   │ str      │ str        │ str  │ i64       │ datetime[μs, UTC]  │ f64   │
├───────────┼──────────┼───────┼──────────┼────────────┼──────┼───────────┼────────────────────┼───────┤
│ Nordic    │ Valhalla │ T1    │ forecast │ WindTurb…  │ MW   │ 7         │ 2026-04-03 14:00:… │ 2.1   │
│ Nordic    │ Valhalla │ T1    │ forecast │ WindTurb…  │ MW   │ 7         │ 2026-04-03 15:00:… │ 1.8   │
│ Nordic    │ Valhalla │ T2    │ forecast │ WindTurb…  │ MW   │ 9         │ 2026-04-03 14:00:… │ 2.3   │
│ Nordic    │ Gotland  │ PV1   │ forecast │ PVSystem   │ kW   │ 11        │ 2026-04-03 14:00:… │ 380.0 │
│ …         │ …        │ …     │ …        │ …          │ …    │ …         │ …                  │ …     │
└───────────┴──────────┴───────┴──────────┴────────────┴──────┴───────────┴────────────────────┴───────┘
```

### The Fluent Alternative

For interactive exploration (notebooks, REPL), the fluent API reads at any hierarchy level without building manifests:

```python
pc.org("rebase-energy").site("Valhalla").asset("T1").read(role="forecast")
pc.org("rebase-energy").site("Valhalla").read(role="forecast")           # all assets
pc.org("rebase-energy").portfolio("Nordic").read(role="forecast")         # all sites
```

Under the hood, the fluent API uses the same `_resolve_series()` → `td.read()` pipeline. The hierarchy level determines which filters are applied to the resolution SQL.

---

*This is a living document. Last updated: 2026-04-03.*
