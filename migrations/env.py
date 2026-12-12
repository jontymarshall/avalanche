"""Alembic environment: the models' metadata, on the connection `avalanchedb.migrate` gives or on
DATABASE_URL."""

from alembic import context

from avalanchedb.db import database_url, make_engine
from avalanchedb.models import Base

config = context.config


def run_migrations(connection) -> None:  # noqa: ANN001
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


connection = config.attributes.get("connection")
if connection is not None:
    run_migrations(connection)
else:  # the `alembic` command line
    url = database_url()
    if url is None:
        raise SystemExit("set DATABASE_URL to the database to migrate")
    with make_engine(url).connect() as connection:
        run_migrations(connection)
        connection.commit()
