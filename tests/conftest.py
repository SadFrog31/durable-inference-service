import os
import uuid

import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from inference import queue


@pytest.fixture
def database(monkeypatch):
    schema = "test_" + uuid.uuid4().hex
    with queue.connect() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setenv(
        "DATABASE_URL",
        make_conninfo(os.environ["DATABASE_URL"], options=f"-c search_path={schema}"),
    )
    try:
        queue.init(10)
        yield
    finally:
        with queue.connect() as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
