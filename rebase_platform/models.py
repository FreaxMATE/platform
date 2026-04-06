"""
SQLAlchemy declarative models for the platform schema.

Tables: organization, user, org_member, api_key, org_portfolio.
All live in the ``platform`` Postgres schema.
"""

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


# Proxy: register energydb.collection in this MetaData so cross-schema FKs resolve.
# Only declares the PK — the real table is created by energydb.create().
sa.Table(
    "collection", Base.metadata,
    sa.Column("collection_id", sa.BigInteger, primary_key=True),
    schema="energydb",
)


class OrgTable(Base):
    __tablename__ = "organization"

    org_id = sa.Column(sa.BigInteger, sa.Identity(always=False), primary_key=True)
    name = sa.Column(sa.Text, nullable=False, unique=True)
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(),
    )

    __table_args__ = ({"schema": "platform"},)


class UserTable(Base):
    __tablename__ = "user"

    user_id = sa.Column(sa.BigInteger, sa.Identity(always=False), primary_key=True)
    email = sa.Column(sa.Text, nullable=False, unique=True)
    name = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(),
    )

    __table_args__ = ({"schema": "platform"},)


class OrgMemberTable(Base):
    __tablename__ = "org_member"

    org_id = sa.Column(
        sa.BigInteger,
        sa.ForeignKey("platform.organization.org_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id = sa.Column(
        sa.BigInteger,
        sa.ForeignKey("platform.user.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    role = sa.Column(sa.Text, nullable=False, server_default=sa.text("'member'"))

    __table_args__ = (
        sa.CheckConstraint(
            "role IN ('admin', 'member')",
            name="valid_org_role",
        ),
        {"schema": "platform"},
    )


class ApiKeyTable(Base):
    __tablename__ = "api_key"

    key_id = sa.Column(sa.BigInteger, sa.Identity(always=False), primary_key=True)
    org_id = sa.Column(
        sa.BigInteger,
        sa.ForeignKey("platform.organization.org_id", ondelete="CASCADE"),
        nullable=False,
    )
    key_hash = sa.Column(sa.Text, nullable=False)
    name = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(),
    )
    expires_at = sa.Column(sa.DateTime(timezone=True), nullable=True)

    __table_args__ = ({"schema": "platform"},)


class OrgPortfolioTable(Base):
    __tablename__ = "org_portfolio"

    org_id = sa.Column(
        sa.BigInteger,
        sa.ForeignKey("platform.organization.org_id", ondelete="CASCADE"),
        primary_key=True,
    )
    portfolio_id = sa.Column(
        sa.BigInteger,
        sa.ForeignKey("energydb.collection.collection_id", ondelete="CASCADE"),
        primary_key=True,
    )

    __table_args__ = ({"schema": "platform"},)
