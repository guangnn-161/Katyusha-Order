from __future__ import annotations
from logging.config import fileConfig
from alembic import context
from sqlalchemy import engine_from_config, pool
from app.core.config import get_settings
from app.db.base import Base
from app.db import models  # noqa: F401

config=context.config
if config.config_file_name is not None:fileConfig(config.config_file_name)
config.set_main_option("sqlalchemy.url", f"sqlite:///{get_settings().db_path}")
target_metadata=Base.metadata

def run_migrations_offline():
    context.configure(url=config.get_main_option("sqlalchemy.url"),target_metadata=target_metadata,literal_binds=True,compare_type=True,render_as_batch=True)
    with context.begin_transaction():context.run_migrations()

def run_migrations_online():
    connectable=engine_from_config(config.get_section(config.config_ini_section,{}),prefix="sqlalchemy.",poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection,target_metadata=target_metadata,compare_type=True,render_as_batch=True)
        with context.begin_transaction():context.run_migrations()

run_migrations_offline() if context.is_offline_mode() else run_migrations_online()
