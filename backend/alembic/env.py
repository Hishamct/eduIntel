from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

import sys
import os
sys.path.append(os.getcwd())

from app.core.database import Base
from app.institutions import models as institutions_models  # noqa: F401
from app.users import models as users_models  # noqa: F401 -- import so tables register on Base.metadata
from app.auth import models as auth_models    # noqa: F401
from app.student import models as student_models  # noqa: F401
from app.teacher import models as teacher_models  # noqa: F401
from app.admin import models as admin_models  # noqa: F401
from app.observability import models as observability_models  # noqa: F401
from app.announcements import models as announcement_models  # noqa: F401
from app.agents import models as agents_models  # noqa: F401
from app.exams import models as exams_models  # noqa: F401
from app.jobs import models as jobs_models  # noqa: F401
from app.notifications import models as notifications_models  # noqa: F401
target_metadata = Base.metadata
# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Allow environment variable override for DATABASE_URL (12-factor standard)
if os.environ.get("MIGRATION_DATABASE_URL"):
    config.set_main_option("sqlalchemy.url", os.environ["MIGRATION_DATABASE_URL"])
elif (os.environ.get("ENVIRONMENT") == "testing" or os.environ.get("EDUINTEL_TEST_MODE") == "true") and os.environ.get("TEST_DATABASE_URL"):
    config.set_main_option("sqlalchemy.url", os.environ["TEST_DATABASE_URL"])
elif os.environ.get("DATABASE_URL"):
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata


# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


# def run_migrations_online() -> None:
#     """Run migrations in 'online' mode.

#     In this scenario we need to create an Engine
#     and associate a connection with the context.

#     """
#     connectable = engine_from_config(
#         config.get_section(config.config_ini_section, {}),
#         prefix="sqlalchemy.",
#         poolclass=pool.NullPool,
#     )

#     with connectable.connect() as connection:
#         context.configure(
#             connection=connection, target_metadata=target_metadata
#         )

#         with context.begin_transaction():
#             context.run_migrations()
import asyncio
from sqlalchemy.ext.asyncio import async_engine_from_config


def do_run_migrations(connection):
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations():
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode using an async engine."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
