"""PostgreSQL connection pool.

Usage:
    with pool.connection() as conn:
        conn.execute("SELECT ...", (value,))

Each `with` block is one transaction: it commits at the end, or rolls back
if an exception is raised inside it.
"""
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import settings

pool = ConnectionPool(
    settings.database_url,
    min_size=1,
    max_size=10,
    open=False,  # opened when the web app or the worker starts
    kwargs={"row_factory": dict_row},  # rows come back as dicts
    check=ConnectionPool.check_connection,  # replace connections that died
)
