import os
from logging.config import fileConfig

from sqlalchemy import create_engine, pool

from alembic import context
from bronze.models import Base  # importe tous les modèles : remplit Base.metadata
import silver.models  # noqa: F401  (enregistre les tables du schéma silver dans Base.metadata)

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


SCHEMAS = {"bronze", "silver"}


def include_name(name, type_, parent_names):
    """Limite l'autogénération aux schémas `bronze` et `silver` et à leurs tables déclarées."""
    if type_ == "schema":
        return name in (None, *SCHEMAS)
    if type_ == "table":
        schema = parent_names["schema_name"]
        return schema in SCHEMAS and f"{schema}.{name}" in target_metadata.tables
    return True


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    context.configure(
        url=os.environ["DATABASE_URL"],
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_schemas=True,
        include_name=include_name,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    # L'URL vient de l'environnement (jamais de alembic.ini).
    connectable = create_engine(os.environ["DATABASE_URL"], poolclass=pool.NullPool)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_schemas=True,
            include_name=include_name,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
