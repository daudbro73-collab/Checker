"""Alembic env stub — use with: alembic revision --autogenerate && alembic upgrade head"""
from logging.config import fileConfig
import os
import sys
from pathlib import Path

from sqlalchemy import engine_from_config, pool
from alembic import context

# The `alembic` console script does NOT put the working directory on sys.path
# (only `python -m alembic` does), so `from database import Base` failed in CI and
# in the container with ModuleNotFoundError. Make the backend dir importable
# regardless of how alembic is invoked.
_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

from database import Base  # noqa
target_metadata = Base.metadata

db_url = os.getenv("DATABASE_URL", "sqlite:///./aml.db")
config.set_main_option("sqlalchemy.url", db_url)


def run_migrations_offline():
    url = config.get_main_option("sqlalchemy.url")
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    connectable = engine_from_config(
        config.get_section(config.config_ini_section),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
