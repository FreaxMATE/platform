"""Alembic environment configuration.

Imports metadata from all three packages so a single migration chain
manages the entire Postgres schema.
"""

import os
from logging.config import fileConfig

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

load_dotenv()

# Alembic Config object
config = context.config

# Set up logging from alembic.ini
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Import all three Bases — Alembic diffs their combined metadata
from timedb.models import Base as TimeDBBase
from energydb.models import Base as EnergyDBBase
from rebase_platform.models import Base as PlatformBase

target_metadata = [
    TimeDBBase.metadata,
    EnergyDBBase.metadata,
    PlatformBase.metadata,
]

# Each schema is authoritatively owned by one metadata object.
# Proxy tables (e.g. energydb re-declaring timedb.series for FK resolution)
# must be skipped during autogenerate to avoid duplicate CREATE TABLE ops.
_SCHEMA_OWNERS = {
    "timedb": TimeDBBase.metadata,
    "energydb": EnergyDBBase.metadata,
    "platform": PlatformBase.metadata,
}


def include_object(object, name, type_, reflected, compare_to):
    """Skip proxy tables whose schema belongs to a different metadata."""
    if type_ == "table" and hasattr(object, "schema") and object.schema:
        owner = _SCHEMA_OWNERS.get(object.schema)
        if owner is not None and object.metadata is not owner:
            return False
    return True


def get_url() -> str:
    """Resolve the database URL from env or alembic.ini.

    Ensures the psycopg v3 dialect (``postgresql+psycopg://``) is used,
    since this project depends on psycopg 3, not psycopg2.
    """
    url = (
        os.environ.get("PLATFORM_PG_DSN")
        or os.environ.get("DATABASE_URL")
        or config.get_main_option("sqlalchemy.url", "")
    )
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (generate SQL without connecting)."""
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_schemas=True,
        version_table_schema="platform",
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode (connect to the database)."""
    connectable = create_engine(get_url())

    with connectable.connect() as connection:
        # Create schemas before running migrations
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS timedb"))
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS energydb"))
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS platform"))
        connection.commit()

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_schemas=True,
            version_table_schema="platform",
            include_object=include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
