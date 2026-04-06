"""PlatformClient — composes TimeDataClient and EnergyDataClient with multi-tenancy."""

from __future__ import annotations

import hashlib
import secrets
import warnings
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import pandas as pd
import polars as pl
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from timedb import TimeDataClient
from timedb.types import InsertResult
from energydb import EnergyDataClient, ApplyPlan

from rebase_platform.models import (
    ApiKeyTable,
    OrgPortfolioTable,
    OrgTable,
)

# Platform routing columns (order matters for output)
_PLATFORM_COLS = ("portfolio", "site", "asset", "role")
_PLATFORM_META_COLS = ("asset_type",)


class PlatformClient:
    """Multi-tenant platform client composing timedb and energydb.

    - **Reads** use the SQLAlchemy engine for cross-domain ORM queries.
    - **Writes** use ``td.connection()`` with explicit transaction blocks
      to ensure atomicity across schemas.
    """

    def __init__(self, pg_url: str, ch_url: str):
        self._pg_url = pg_url
        self.td = TimeDataClient(pg_conninfo=pg_url, ch_url=ch_url)
        self.edb = EnergyDataClient(td=self.td)
        # SQLAlchemy needs the +psycopg dialect for psycopg v3
        sa_url = pg_url.replace("postgresql://", "postgresql+psycopg://", 1)
        self.engine = create_engine(sa_url)

    def migrate(self):
        """Create or upgrade all database schemas.

        - PostgreSQL: runs Alembic migrations (timedb + energydb + platform schemas)
        - ClickHouse: runs raw DDL for values tables
        """
        from alembic import command
        from alembic.config import Config

        alembic_cfg = Config()
        # Path works for editable installs. For wheel packaging, include
        # alembic/ in package_data or set ALEMBIC_SCRIPT_LOCATION env var.
        alembic_cfg.set_main_option(
            "script_location",
            str(Path(__file__).resolve().parent.parent / "alembic"),
        )
        sa_url = self._pg_url.replace("postgresql://", "postgresql+psycopg://", 1)
        alembic_cfg.set_main_option("sqlalchemy.url", sa_url)
        command.upgrade(alembic_cfg, "head")

        self.td.create_clickhouse()

    def close(self):
        self.td.close()
        self.engine.dispose()

    def org(self, name_or_id: Union[str, int]) -> "OrgNode":
        """Start a fluent hierarchy traversal for an organization.

        Args:
            name_or_id: Organization name (str) or ID (int).

        Returns:
            An :class:`~rebase_platform.navigator.OrgNode` for chaining.
        """
        from rebase_platform.navigator import OrgNode

        if isinstance(name_or_id, int):
            return OrgNode(self, {"org_id": name_or_id})
        return OrgNode(self, {"org_name": name_or_id})

    # ── Auth ────────────────────────────────────────────────

    def create_org(self, name: str) -> int:
        """Create an organization, return its org_id."""
        with Session(self.engine) as s:
            result = s.execute(
                text(
                    "INSERT INTO platform.organization (name) VALUES (:name) "
                    "RETURNING org_id"
                ),
                {"name": name},
            )
            org_id = result.scalar_one()
            s.commit()
        return org_id

    def create_api_key(self, org_id: int, name: str) -> str:
        """Generate an API key for an org. Returns the plaintext key (store it safely)."""
        raw_key = secrets.token_urlsafe(32)
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        with Session(self.engine) as s:
            s.execute(
                text(
                    "INSERT INTO platform.api_key (org_id, key_hash, name) "
                    "VALUES (:org_id, :key_hash, :name)"
                ),
                {"org_id": org_id, "key_hash": key_hash, "name": name},
            )
            s.commit()
        return raw_key

    def authenticate(self, api_key: str) -> Optional[Dict[str, Any]]:
        """Validate an API key. Returns ``{"org_id": ..., "key_name": ...}`` or None."""
        key_hash = hashlib.sha256(api_key.encode()).hexdigest()
        with Session(self.engine) as s:
            row = s.execute(
                text(
                    "SELECT k.org_id, k.name, o.name AS org_name "
                    "FROM platform.api_key k "
                    "JOIN platform.organization o ON k.org_id = o.org_id "
                    "WHERE k.key_hash = :key_hash "
                    "AND (k.expires_at IS NULL OR k.expires_at > now())"
                ),
                {"key_hash": key_hash},
            ).fetchone()
        if row is None:
            return None
        return {"org_id": row[0], "key_name": row[1], "org_name": row[2]}

    # ── Org structure ───────────────────────────────────────

    def apply_org_structure(
        self,
        org_id: int,
        config: dict,
        *,
        dry_run: bool = False,
        allow_delete: bool = False,
    ) -> ApplyPlan:
        """Apply declared structure for an org.

        Wraps ``edb.apply()`` and links created portfolios to the org.
        """
        plan = self.edb.apply(config, dry_run=dry_run, allow_delete=allow_delete)
        if not dry_run:
            # Link new portfolios to org
            for pid in plan.created_portfolio_ids:
                with Session(self.engine) as s:
                    s.execute(
                        text(
                            "INSERT INTO platform.org_portfolio (org_id, portfolio_id) "
                            "VALUES (:org_id, :pid) ON CONFLICT DO NOTHING"
                        ),
                        {"org_id": org_id, "pid": pid},
                    )
                    s.commit()
        return plan

    def get_portfolios(self, org_id: int) -> List[Dict[str, Any]]:
        """List portfolios for an org."""
        with Session(self.engine) as s:
            rows = s.execute(
                text(
                    "SELECT c.collection_id, c.name "
                    "FROM platform.org_portfolio op "
                    "JOIN energydb.collection c ON op.portfolio_id = c.collection_id "
                    "WHERE op.org_id = :org_id "
                    "ORDER BY c.name"
                ),
                {"org_id": org_id},
            ).fetchall()
        return [{"portfolio_id": r[0], "name": r[1]} for r in rows]

    def get_assets(
        self,
        org_id: int,
        asset_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List assets for an org, optionally filtered by type."""
        query = (
            "SELECT a.asset_id, a.asset_type, a.name, c.name AS site_name "
            "FROM energydb.asset a "
            "JOIN energydb.collection c ON a.collection_id = c.collection_id "
            "WHERE c.collection_id IN ("
            "  WITH RECURSIVE tree AS ("
            "    SELECT collection_id FROM energydb.collection "
            "    WHERE collection_id IN ("
            "      SELECT portfolio_id FROM platform.org_portfolio WHERE org_id = :org_id"
            "    )"
            "    UNION ALL"
            "    SELECT c2.collection_id FROM energydb.collection c2 "
            "    JOIN tree t ON c2.parent_id = t.collection_id"
            "  ) SELECT collection_id FROM tree"
            ")"
        )
        params: Dict[str, Any] = {"org_id": org_id}
        if asset_type:
            query += " AND a.asset_type = :asset_type"
            params["asset_type"] = asset_type
        query += " ORDER BY a.asset_type, a.name"

        with Session(self.engine) as s:
            rows = s.execute(text(query), params).fetchall()
        return [
            {"asset_id": r[0], "asset_type": r[1], "name": r[2], "site": r[3]}
            for r in rows
        ]

    # ── Multi-series data operations ───────────────────────

    def write(
        self,
        org_id: int,
        df: Union[pd.DataFrame, pl.DataFrame],
        *,
        role: Optional[str] = None,
        run_cols: Optional[List[str]] = None,
        knowledge_time: Optional[datetime] = None,
        unit: Optional[str] = None,
        workflow_id: Optional[str] = None,
        run_start_time: Optional[datetime] = None,
        run_finish_time: Optional[datetime] = None,
        run_params: Optional[dict] = None,
    ) -> List[InsertResult]:
        """Write multi-series data in long/tidy format using platform columns.

        The DataFrame must contain ``valid_time``, ``value``, and routing
        columns (``asset``, ``role``, optionally ``site`` and ``portfolio``)
        to identify which series each row targets.

        Args:
            org_id: Organization ID.
            df: Long-format DataFrame with routing + data columns.
            role: Broadcast role for all rows.  If set, a ``role`` column
                in the DataFrame is not required.
            run_cols: Columns that define run identity.  Each unique
                combination becomes a separate run.
            knowledge_time: When this data was known.  Can also be a column.
            unit: Data unit (for conversion).  Can also be a column.
            workflow_id: Identifier for the workflow producing this data.
            run_start_time: When the producing run started.
            run_finish_time: When the producing run finished.
            run_params: Arbitrary run metadata.

        Returns:
            List of InsertResult (one per series × run combination).
        """
        pl_df = _to_polars(df)
        pl_df = self._apply_routing_defaults(org_id, pl_df, role)

        # Resolve platform columns to series_ids
        routing_cols = [c for c in _PLATFORM_COLS if c in pl_df.columns]
        identities = pl_df.select(routing_cols).unique()
        mapping = self._resolve_series(org_id, identities)

        # Join series_id onto the data
        pl_df = pl_df.join(mapping.select(routing_cols + ["series_id"]), on=routing_cols, how="left")
        unmatched = pl_df.filter(pl.col("series_id").is_null())
        if len(unmatched) > 0:
            bad = unmatched.select(routing_cols).unique()
            raise ValueError(f"No matching series for:\n{bad}")

        # Drop platform routing columns, keep series_id + data columns
        drop_cols = [c for c in _PLATFORM_COLS if c in pl_df.columns]
        pl_df = pl_df.drop(drop_cols)

        return self.td.write(
            pl_df,
            series_col="series_id",
            run_cols=run_cols,
            knowledge_time=knowledge_time,
            unit=unit,
            workflow_id=workflow_id,
            run_start_time=run_start_time,
            run_finish_time=run_finish_time,
            run_params=run_params,
        )

    def read(
        self,
        org_id: int,
        manifest: Union[pd.DataFrame, pl.DataFrame],
        *,
        role: Optional[str] = None,
        start_valid: Optional[datetime] = None,
        end_valid: Optional[datetime] = None,
        start_known: Optional[datetime] = None,
        end_known: Optional[datetime] = None,
        overlapping: bool = False,
        include_updates: bool = False,
    ) -> pl.DataFrame:
        """Read multi-series data using a platform-native manifest.

        The manifest specifies which series to read using platform columns
        (``asset``, ``role``, optionally ``site`` and ``portfolio``).

        Args:
            org_id: Organization ID.
            manifest: DataFrame with routing columns identifying series.
            role: Broadcast role.  If set, ``role`` column is optional.
            start_valid: Start of valid time range (inclusive).
            end_valid: End of valid time range (exclusive).
            start_known: Start of knowledge_time range (inclusive).
            end_known: End of knowledge_time range (exclusive).
            overlapping: If True, return all forecast versions.
            include_updates: If True, include correction history.

        Returns:
            Polars DataFrame with platform columns + data columns.
        """
        pl_manifest = _to_polars(manifest)
        pl_manifest = self._apply_routing_defaults(org_id, pl_manifest, role)

        routing_cols = [c for c in _PLATFORM_COLS if c in pl_manifest.columns]
        mapping = self._resolve_series(org_id, pl_manifest.select(routing_cols).unique())

        # Build a series_id manifest for timedb (use _sid to avoid column name
        # collision — timedb's read pipeline internally renames to "series_id")
        td_manifest = mapping.select(pl.col("series_id").alias("_sid")).unique()
        result = self.td.read(
            td_manifest,
            series_col="_sid",
            start_valid=start_valid,
            end_valid=end_valid,
            start_known=start_known,
            end_known=end_known,
            overlapping=overlapping,
            include_updates=include_updates,
        )

        # Join platform columns onto the result
        meta_cols = routing_cols + list(_PLATFORM_META_COLS) + ["series_id"]
        meta = mapping.select([c for c in meta_cols if c in mapping.columns]).unique()
        result = result.join(meta, on="series_id", how="left")

        # Reorder: platform cols first, then data cols
        platform_first = [c for c in meta_cols if c in result.columns]
        other = [c for c in result.columns if c not in platform_first]
        return result.select(platform_first + other)

    def read_relative(
        self,
        org_id: int,
        manifest: Union[pd.DataFrame, pl.DataFrame],
        *,
        role: Optional[str] = None,
        window_length: Optional[timedelta] = None,
        issue_offset: Optional[timedelta] = None,
        start_window: Optional[datetime] = None,
        start_valid: Optional[datetime] = None,
        end_valid: Optional[datetime] = None,
        days_ahead: Optional[int] = None,
        time_of_day: Optional[dt_time] = None,
    ) -> pl.DataFrame:
        """Read overlapping series with per-window knowledge_time cutoff.

        Same manifest format as :meth:`read`.  All matched series must be
        overlapping (versioned).

        Args:
            org_id: Organization ID.
            manifest: DataFrame with routing columns identifying series.
            role: Broadcast role.
            window_length: Length of each window.
            issue_offset: Offset from window start for knowledge_time cutoff.
            start_window: First window start.
            start_valid: Start of valid time range.
            end_valid: End of valid time range.
            days_ahead: Daily shorthand — number of days ahead.
            time_of_day: Daily shorthand — issue time of day.

        Returns:
            Polars DataFrame with platform columns + data columns.
        """
        pl_manifest = _to_polars(manifest)
        pl_manifest = self._apply_routing_defaults(org_id, pl_manifest, role)

        routing_cols = [c for c in _PLATFORM_COLS if c in pl_manifest.columns]
        mapping = self._resolve_series(org_id, pl_manifest.select(routing_cols).unique())

        td_manifest = mapping.select(pl.col("series_id").alias("_sid")).unique()
        result = self.td.read_relative(
            td_manifest,
            series_col="_sid",
            window_length=window_length,
            issue_offset=issue_offset,
            start_window=start_window,
            start_valid=start_valid,
            end_valid=end_valid,
            days_ahead=days_ahead,
            time_of_day=time_of_day,
        )

        meta_cols = routing_cols + list(_PLATFORM_META_COLS) + ["series_id"]
        meta = mapping.select([c for c in meta_cols if c in mapping.columns]).unique()
        result = result.join(meta, on="series_id", how="left")

        platform_first = [c for c in meta_cols if c in result.columns]
        other = [c for c in result.columns if c not in platform_first]
        return result.select(platform_first + other)

    # ── Resolution helpers ─────────────────────────────────

    def _infer_portfolio(self, org_id: int) -> Optional[str]:
        """If org has exactly one portfolio, return its name.  Otherwise None."""
        portfolios = self.get_portfolios(org_id)
        if len(portfolios) == 1:
            return portfolios[0]["name"]
        return None

    def _apply_routing_defaults(
        self,
        org_id: int,
        pl_df: pl.DataFrame,
        role: Optional[str],
    ) -> pl.DataFrame:
        """Apply broadcast role and portfolio inference to a DataFrame."""
        # Broadcast role kwarg
        if role is not None:
            if "role" in pl_df.columns:
                raise ValueError(
                    "Cannot pass role= kwarg when DataFrame already has a 'role' column."
                )
            pl_df = pl_df.with_columns(pl.lit(role).alias("role"))
        if "role" not in pl_df.columns:
            raise ValueError("'role' column or role= kwarg is required.")

        # Validate asset column
        if "asset" not in pl_df.columns:
            raise ValueError("'asset' column is required.")

        # Portfolio inference
        if "portfolio" not in pl_df.columns:
            portfolio_name = self._infer_portfolio(org_id)
            if portfolio_name is None:
                names = [p["name"] for p in self.get_portfolios(org_id)]
                raise ValueError(
                    f"Org has {len(names)} portfolios; 'portfolio' column is required. "
                    f"Portfolios: {names}"
                )
            pl_df = pl_df.with_columns(pl.lit(portfolio_name).alias("portfolio"))

        return pl_df

    def _resolve_series(
        self,
        org_id: int,
        identities: pl.DataFrame,
    ) -> pl.DataFrame:
        """Resolve platform routing columns to series_ids via energydb SQL.

        Args:
            org_id: Organization ID (for scoping).
            identities: Unique combinations of routing columns
                (portfolio, site, asset, role).

        Returns:
            Polars DataFrame with routing columns + series_id, asset_type.
        """
        has_site = "site" in identities.columns

        # Fetch all matching series for this org in one query
        query = (
            "SELECT p.name AS portfolio, "
            "       s.name AS site, "
            "       a.name AS asset, "
            "       aser.role, "
            "       a.asset_type, "
            "       aser.series_id "
            "FROM energydb.asset_series aser "
            "JOIN energydb.asset a ON aser.asset_id = a.asset_id "
            "JOIN energydb.collection s ON a.collection_id = s.collection_id "
            "JOIN energydb.collection p ON s.parent_id = p.collection_id "
            "JOIN platform.org_portfolio op ON op.portfolio_id = p.collection_id "
            "WHERE op.org_id = :org_id"
        )

        with Session(self.engine) as sess:
            rows = sess.execute(text(query), {"org_id": org_id}).fetchall()

        if not rows:
            raise ValueError(f"No series found for org_id={org_id}")

        all_series = pl.DataFrame(
            {
                "portfolio": [r[0] for r in rows],
                "site": [r[1] for r in rows],
                "asset": [r[2] for r in rows],
                "role": [r[3] for r in rows],
                "asset_type": [r[4] for r in rows],
                "series_id": [r[5] for r in rows],
            }
        )

        # Join requested identities against available series
        join_cols = [c for c in _PLATFORM_COLS if c in identities.columns]
        mapping = identities.join(all_series, on=join_cols, how="left")

        unmatched = mapping.filter(pl.col("series_id").is_null())
        if len(unmatched) > 0:
            bad = unmatched.select(join_cols)
            raise ValueError(f"No matching series for:\n{bad}")

        return mapping

    # ── Legacy single-series methods (deprecated) ──────────

    def post_forecast(
        self,
        org_id: int,
        site: str,
        asset: str,
        data,
        role: str = "forecast",
    ):
        """Write data for a single asset series.

        .. deprecated:: Use :meth:`write` instead.
        """
        warnings.warn(
            "post_forecast() is deprecated, use write() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        query = (
            "SELECT aser.series_id "
            "FROM energydb.asset_series aser "
            "JOIN energydb.asset a ON aser.asset_id = a.asset_id "
            "JOIN energydb.collection c ON a.collection_id = c.collection_id "
            "WHERE aser.role = :role AND a.name = :asset AND c.name = :site "
            "AND c.collection_id IN ("
            "  WITH RECURSIVE tree AS ("
            "    SELECT collection_id FROM energydb.collection "
            "    WHERE collection_id IN ("
            "      SELECT portfolio_id FROM platform.org_portfolio WHERE org_id = :org_id"
            "    )"
            "    UNION ALL"
            "    SELECT c2.collection_id FROM energydb.collection c2 "
            "    JOIN tree t ON c2.parent_id = t.collection_id"
            "  ) SELECT collection_id FROM tree"
            ")"
        )
        with Session(self.engine) as s:
            row = s.execute(
                text(query),
                {"org_id": org_id, "site": site, "asset": asset, "role": role},
            ).fetchone()

        if row is None:
            raise ValueError(
                f"No {role} series found for asset '{asset}' at site '{site}'"
            )

        series_id = row[0]
        self.td.get_series(series_id=series_id).insert(data)

    def read_forecast(
        self,
        org_id: int,
        site: Optional[str] = None,
        asset: Optional[str] = None,
        start=None,
        end=None,
    ):
        """Read forecast data for an org's assets.

        .. deprecated:: Use :meth:`read` instead.
        """
        warnings.warn(
            "read_forecast() is deprecated, use read() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        query = (
            "SELECT aser.series_id "
            "FROM energydb.asset_series aser "
            "JOIN energydb.asset a ON aser.asset_id = a.asset_id "
            "JOIN energydb.collection c ON a.collection_id = c.collection_id "
            "WHERE aser.role = 'forecast' "
            "AND c.collection_id IN ("
            "  WITH RECURSIVE tree AS ("
            "    SELECT collection_id FROM energydb.collection "
            "    WHERE collection_id IN ("
            "      SELECT portfolio_id FROM platform.org_portfolio WHERE org_id = :org_id"
            "    )"
            "    UNION ALL"
            "    SELECT c2.collection_id FROM energydb.collection c2 "
            "    JOIN tree t ON c2.parent_id = t.collection_id"
            "  ) SELECT collection_id FROM tree"
            ")"
        )
        params: Dict[str, Any] = {"org_id": org_id}
        if site:
            query += " AND c.name = :site"
            params["site"] = site
        if asset:
            query += " AND a.name = :asset"
            params["asset"] = asset

        with Session(self.engine) as s:
            rows = s.execute(text(query), params).fetchall()
        series_ids = [r[0] for r in rows]

        if not series_ids:
            return None

        results = []
        for sid in series_ids:
            ts = self.td.get_series(series_id=sid).read(
                start_valid=start,
                end_valid=end,
            )
            results.append(ts)

        if len(results) == 1:
            return results[0]
        return results


def _to_polars(df: Union[pd.DataFrame, pl.DataFrame]) -> pl.DataFrame:
    """Convert a pandas or polars DataFrame to polars."""
    if isinstance(df, pd.DataFrame):
        return pl.from_pandas(df)
    return df
