import uuid

import pytest
from psycopg import sql

from inference import queue


@pytest.fixture
def database(monkeypatch):
    schema = "test_" + uuid.uuid4().hex
    with queue.connect() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    try:
        queue.init(10)
        yield
    finally:
        with queue.connect() as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
