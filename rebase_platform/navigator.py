"""Fluent hierarchy traversal for the Rebase Energy platform.

Provides chainable node classes so users can navigate the
Organization -> Portfolio -> Site -> Asset hierarchy naturally::

    pc.org('rebase-energy').portfolio('Nordic').site('Valhalla').asset('T1').read()
    pc.org('rebase-energy').site('Valhalla').list()
"""

from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta
from typing import TYPE_CHECKING, Optional, Union

import polars as pl
from sqlalchemy import text
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from rebase_platform.client import PlatformClient


class _BaseNode:
    """Shared infrastructure for all hierarchy nodes."""

    def __init__(self, client: PlatformClient, context: dict):
        self._client = client
        self._context = context

    # ── Resolution helpers ─────────────────────────────────

    def _resolve_org_id(self) -> int:
        """Return org_id, resolving from name if necessary."""
        if "org_id" in self._context:
            return self._context["org_id"]

        org_name = self._context["org_name"]
        with Session(self._client.engine) as s:
            row = s.execute(
                text("SELECT org_id FROM platform.organization WHERE name = :name"),
                {"name": org_name},
            ).fetchone()
        if row is None:
            raise ValueError(f"Organization '{org_name}' not found")
        self._context["org_id"] = row[0]
        return row[0]

    def _resolve_series(self, role: Optional[str] = None) -> pl.DataFrame:
        """Resolve series scoped to this node's context.

        Returns a DataFrame with columns:
            portfolio, site, asset, role, asset_type, series_id
        """
        org_id = self._resolve_org_id()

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
        params: dict = {"org_id": org_id}

        if "portfolio_name" in self._context:
            query += " AND p.name = :portfolio_name"
            params["portfolio_name"] = self._context["portfolio_name"]
        if "site_name" in self._context:
            query += " AND s.name = :site_name"
            params["site_name"] = self._context["site_name"]
        if "asset_name" in self._context:
            query += " AND a.name = :asset_name"
            params["asset_name"] = self._context["asset_name"]
        if "asset_type" in self._context:
            query += " AND a.asset_type = :asset_type"
            params["asset_type"] = self._context["asset_type"]
        if role is not None:
            query += " AND aser.role = :role"
            params["role"] = role

        with Session(self._client.engine) as sess:
            rows = sess.execute(text(query), params).fetchall()

        if not rows:
            raise ValueError(f"No series found for {self}")

        return pl.DataFrame(
            {
                "portfolio": [r[0] for r in rows],
                "site": [r[1] for r in rows],
                "asset": [r[2] for r in rows],
                "role": [r[3] for r in rows],
                "asset_type": [r[4] for r in rows],
                "series_id": [r[5] for r in rows],
            }
        )

    # ── Terminal methods ───────────────────────────────────

    def read(
        self,
        *,
        role: Optional[str] = None,
        start_valid: Optional[datetime] = None,
        end_valid: Optional[datetime] = None,
        start_known: Optional[datetime] = None,
        end_known: Optional[datetime] = None,
        overlapping: bool = False,
        include_updates: bool = False,
    ) -> pl.DataFrame:
        """Read all timeseries data scoped to this node."""
        mapping = self._resolve_series(role=role)

        td_manifest = mapping.select(pl.col("series_id").alias("_sid")).unique()
        result = self._client.td.read(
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
        meta = mapping.select(
            "portfolio", "site", "asset", "role", "asset_type", "series_id"
        ).unique()
        result = result.join(meta, on="series_id", how="left")

        # Reorder: platform cols first
        platform_cols = ["portfolio", "site", "asset", "role", "asset_type", "series_id"]
        existing = [c for c in platform_cols if c in result.columns]
        other = [c for c in result.columns if c not in existing]
        return result.select(existing + other)

    def read_relative(
        self,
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
        """Read overlapping series with per-window knowledge_time cutoff."""
        mapping = self._resolve_series(role=role)

        td_manifest = mapping.select(pl.col("series_id").alias("_sid")).unique()
        result = self._client.td.read_relative(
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

        meta = mapping.select(
            "portfolio", "site", "asset", "role", "asset_type", "series_id"
        ).unique()
        result = result.join(meta, on="series_id", how="left")

        platform_cols = ["portfolio", "site", "asset", "role", "asset_type", "series_id"]
        existing = [c for c in platform_cols if c in result.columns]
        other = [c for c in result.columns if c not in existing]
        return result.select(existing + other)

    def plot(self, *, role: Optional[str] = None, **read_kwargs):
        """Read data then plot with Plotly. Returns a plotly Figure."""
        import plotly.express as px

        df = self.read(role=role, **read_kwargs)

        # Build a label column for each line: "site / asset (role)"
        label = (
            df.select(
                pl.concat_str(
                    [pl.col("site"), pl.lit(" / "), pl.col("asset"), pl.lit(" ("), pl.col("role"), pl.lit(")")],
                ).alias("_label")
            )
        )
        plot_df = df.with_columns(label)

        fig = px.line(
            plot_df.to_pandas(),
            x="valid_time",
            y="value",
            color="_label",
            labels={"_label": "Series", "valid_time": "Time", "value": "Value"},
        )
        fig.update_layout(legend_title_text="")
        return fig

    # ── Display ────────────────────────────────────────────

    def __repr__(self) -> str:
        parts = []
        if "org_name" in self._context:
            parts.append(f"org='{self._context['org_name']}'")
        elif "org_id" in self._context:
            parts.append(f"org_id={self._context['org_id']}")
        if "portfolio_name" in self._context:
            parts.append(f"portfolio='{self._context['portfolio_name']}'")
        if "site_name" in self._context:
            parts.append(f"site='{self._context['site_name']}'")
        if "asset_name" in self._context:
            parts.append(f"asset='{self._context['asset_name']}'")
        cls = type(self).__name__
        return f"{cls}({', '.join(parts)})"


class OrgNode(_BaseNode):
    """Node representing an organization. Entry point for hierarchy traversal."""

    def portfolio(self, name: str) -> PortfolioNode:
        """Navigate to a portfolio by name."""
        return PortfolioNode(self._client, {**self._context, "portfolio_name": name})

    def site(self, name: str) -> SiteNode:
        """Navigate to a site by name (skipping portfolio level)."""
        return SiteNode(self._client, {**self._context, "site_name": name})

    def asset(self, name: str, asset_type: Optional[str] = None) -> AssetNode:
        """Navigate to an asset by name (skipping portfolio and site)."""
        ctx = {**self._context, "asset_name": name}
        if asset_type is not None:
            ctx["asset_type"] = asset_type
        return AssetNode(self._client, ctx)

    def list(self) -> pl.DataFrame:
        """List portfolios in this organization."""
        org_id = self._resolve_org_id()
        rows = self._client.get_portfolios(org_id)
        return pl.DataFrame(rows) if rows else pl.DataFrame({"portfolio_id": [], "name": []})


class PortfolioNode(_BaseNode):
    """Node representing a portfolio."""

    def site(self, name: str) -> SiteNode:
        """Navigate to a site by name."""
        return SiteNode(self._client, {**self._context, "site_name": name})

    def asset(self, name: str, asset_type: Optional[str] = None) -> AssetNode:
        """Navigate to an asset by name (skipping site level)."""
        ctx = {**self._context, "asset_name": name}
        if asset_type is not None:
            ctx["asset_type"] = asset_type
        return AssetNode(self._client, ctx)

    def list(self) -> pl.DataFrame:
        """List sites in this portfolio."""
        org_id = self._resolve_org_id()
        portfolio_name = self._context["portfolio_name"]

        query = (
            "SELECT c.collection_id, c.name "
            "FROM energydb.collection c "
            "JOIN energydb.collection p ON c.parent_id = p.collection_id "
            "JOIN platform.org_portfolio op ON op.portfolio_id = p.collection_id "
            "WHERE op.org_id = :org_id AND p.name = :portfolio_name "
            "AND c.collection_type = 'Site' "
            "ORDER BY c.name"
        )
        with Session(self._client.engine) as s:
            rows = s.execute(
                text(query), {"org_id": org_id, "portfolio_name": portfolio_name}
            ).fetchall()

        if not rows:
            return pl.DataFrame({"collection_id": [], "name": []})
        return pl.DataFrame(
            {"collection_id": [r[0] for r in rows], "name": [r[1] for r in rows]}
        )


class SiteNode(_BaseNode):
    """Node representing a site."""

    def asset(self, name: str, asset_type: Optional[str] = None) -> AssetNode:
        """Navigate to an asset by name."""
        ctx = {**self._context, "asset_name": name}
        if asset_type is not None:
            ctx["asset_type"] = asset_type
        return AssetNode(self._client, ctx)

    def list(self) -> pl.DataFrame:
        """List assets in this site."""
        org_id = self._resolve_org_id()
        site_name = self._context["site_name"]

        query = (
            "SELECT a.asset_id, a.name, a.asset_type "
            "FROM energydb.asset a "
            "JOIN energydb.collection s ON a.collection_id = s.collection_id "
            "JOIN energydb.collection p ON s.parent_id = p.collection_id "
            "JOIN platform.org_portfolio op ON op.portfolio_id = p.collection_id "
            "WHERE op.org_id = :org_id AND s.name = :site_name "
        )
        params: dict = {"org_id": org_id, "site_name": site_name}

        if "portfolio_name" in self._context:
            query += "AND p.name = :portfolio_name "
            params["portfolio_name"] = self._context["portfolio_name"]

        query += "ORDER BY a.asset_type, a.name"

        with Session(self._client.engine) as s:
            rows = s.execute(text(query), params).fetchall()

        if not rows:
            return pl.DataFrame({"asset_id": [], "name": [], "asset_type": []})
        return pl.DataFrame(
            {
                "asset_id": [r[0] for r in rows],
                "name": [r[1] for r in rows],
                "asset_type": [r[2] for r in rows],
            }
        )


class AssetNode(_BaseNode):
    """Node representing an asset (leaf of the hierarchy)."""

    def list(self) -> pl.DataFrame:
        """List series (roles) on this asset."""
        org_id = self._resolve_org_id()
        asset_name = self._context["asset_name"]

        query = (
            "SELECT aser.series_id, aser.role, ts.name AS series_name, ts.unit "
            "FROM energydb.asset_series aser "
            "JOIN energydb.asset a ON aser.asset_id = a.asset_id "
            "JOIN energydb.collection s ON a.collection_id = s.collection_id "
            "JOIN energydb.collection p ON s.parent_id = p.collection_id "
            "JOIN platform.org_portfolio op ON op.portfolio_id = p.collection_id "
            "JOIN timedb.series ts ON aser.series_id = ts.series_id "
            "WHERE op.org_id = :org_id AND a.name = :asset_name "
        )
        params: dict = {"org_id": org_id, "asset_name": asset_name}

        if "portfolio_name" in self._context:
            query += "AND p.name = :portfolio_name "
            params["portfolio_name"] = self._context["portfolio_name"]
        if "site_name" in self._context:
            query += "AND s.name = :site_name "
            params["site_name"] = self._context["site_name"]
        if "asset_type" in self._context:
            query += "AND a.asset_type = :asset_type "
            params["asset_type"] = self._context["asset_type"]

        query += "ORDER BY aser.role"

        with Session(self._client.engine) as s:
            rows = s.execute(text(query), params).fetchall()

        if not rows:
            return pl.DataFrame({"series_id": [], "role": [], "series_name": [], "unit": []})
        return pl.DataFrame(
            {
                "series_id": [r[0] for r in rows],
                "role": [r[1] for r in rows],
                "series_name": [r[2] for r in rows],
                "unit": [r[3] for r in rows],
            }
        )
