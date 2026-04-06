"""initial schema: timedb + energydb + platform

Revision ID: 0001
Revises:
Create Date: 2026-04-02
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

# revision identifiers, used by Alembic.
revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── timedb schema ──────────────────────────────────────
    op.create_table(
        "series",
        sa.Column("series_id", sa.BigInteger, sa.Identity(always=False), primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("unit", sa.Text, nullable=False),
        sa.Column("labels", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("overlapping", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("retention", sa.Text, nullable=False, server_default=sa.text("'medium'")),
        sa.Column(
            "inserted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("name", "labels", name="series_identity_uniq"),
        sa.CheckConstraint("length(btrim(name)) > 0", name="series_name_not_empty"),
        sa.CheckConstraint("retention IN ('short', 'medium', 'long')", name="valid_retention"),
        schema="timedb",
    )
    op.create_index(
        "series_labels_gin_idx",
        "series",
        ["labels"],
        schema="timedb",
        postgresql_using="gin",
    )

    # ── energydb schema ────────────────────────────────────
    op.create_table(
        "collection",
        sa.Column("collection_id", sa.BigInteger, sa.Identity(always=False), primary_key=True),
        sa.Column("collection_type", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("properties", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "parent_id",
            sa.BigInteger,
            sa.ForeignKey("energydb.collection.collection_id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("latitude", sa.Float, nullable=True),
        sa.Column("longitude", sa.Float, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "name", "collection_type", "parent_id", name="collection_child_uniq"
        ),
        schema="energydb",
    )
    op.create_index("ix_collection_parent_id", "collection", ["parent_id"], schema="energydb")
    op.create_index(
        "collection_toplevel_uniq",
        "collection",
        ["name", "collection_type"],
        unique=True,
        schema="energydb",
        postgresql_where=sa.text("parent_id IS NULL"),
    )

    op.create_table(
        "asset",
        sa.Column("asset_id", sa.BigInteger, sa.Identity(always=False), primary_key=True),
        sa.Column("asset_type", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("properties", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "collection_id",
            sa.BigInteger,
            sa.ForeignKey("energydb.collection.collection_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("latitude", sa.Float, nullable=True),
        sa.Column("longitude", sa.Float, nullable=True),
        sa.Column("altitude", sa.Float, nullable=True),
        sa.Column("timezone", sa.Text, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("name", "asset_type", "collection_id", name="asset_scoped_uniq"),
        schema="energydb",
    )
    op.create_index("ix_asset_collection_id", "asset", ["collection_id"], schema="energydb")
    op.create_index(
        "ix_asset_properties_gin",
        "asset",
        ["properties"],
        schema="energydb",
        postgresql_using="gin",
    )

    op.create_table(
        "asset_series",
        sa.Column(
            "asset_id",
            sa.BigInteger,
            sa.ForeignKey("energydb.asset.asset_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "series_id",
            sa.BigInteger,
            sa.ForeignKey("timedb.series.series_id"),
            primary_key=True,
        ),
        sa.Column("role", sa.Text, nullable=False),
        schema="energydb",
    )
    op.create_index(
        "ix_asset_series_series_id", "asset_series", ["series_id"], schema="energydb"
    )

    op.create_table(
        "collection_series",
        sa.Column(
            "collection_id",
            sa.BigInteger,
            sa.ForeignKey("energydb.collection.collection_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "series_id",
            sa.BigInteger,
            sa.ForeignKey("timedb.series.series_id"),
            primary_key=True,
        ),
        sa.Column("role", sa.Text, nullable=False),
        schema="energydb",
    )
    op.create_index(
        "ix_collection_series_series_id",
        "collection_series",
        ["series_id"],
        schema="energydb",
    )

    # ── platform schema ────────────────────────────────────
    op.create_table(
        "organization",
        sa.Column("org_id", sa.BigInteger, sa.Identity(always=False), primary_key=True),
        sa.Column("name", sa.Text, nullable=False, unique=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        schema="platform",
    )

    op.create_table(
        "user",
        sa.Column("user_id", sa.BigInteger, sa.Identity(always=False), primary_key=True),
        sa.Column("email", sa.Text, nullable=False, unique=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        schema="platform",
    )

    op.create_table(
        "org_member",
        sa.Column(
            "org_id",
            sa.BigInteger,
            sa.ForeignKey("platform.organization.org_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.BigInteger,
            sa.ForeignKey("platform.user.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("role", sa.Text, nullable=False, server_default=sa.text("'member'")),
        sa.CheckConstraint("role IN ('admin', 'member')", name="valid_org_role"),
        schema="platform",
    )

    op.create_table(
        "api_key",
        sa.Column("key_id", sa.BigInteger, sa.Identity(always=False), primary_key=True),
        sa.Column(
            "org_id",
            sa.BigInteger,
            sa.ForeignKey("platform.organization.org_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key_hash", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        schema="platform",
    )

    op.create_table(
        "org_portfolio",
        sa.Column(
            "org_id",
            sa.BigInteger,
            sa.ForeignKey("platform.organization.org_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "portfolio_id",
            sa.BigInteger,
            sa.ForeignKey("energydb.collection.collection_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        schema="platform",
    )


def downgrade() -> None:
    # platform (reverse order of creation)
    op.drop_table("org_portfolio", schema="platform")
    op.drop_table("api_key", schema="platform")
    op.drop_table("org_member", schema="platform")
    op.drop_table("user", schema="platform")
    op.drop_table("organization", schema="platform")

    # energydb
    op.drop_table("collection_series", schema="energydb")
    op.drop_table("asset_series", schema="energydb")
    op.drop_table("asset", schema="energydb")
    op.drop_table("collection", schema="energydb")

    # timedb
    op.drop_table("series", schema="timedb")
