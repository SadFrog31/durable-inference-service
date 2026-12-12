import psycopg
import pytest

from inference import queue as q


def test_schema(database):
    q.init(10)
    with pytest.raises(ValueError):
        q.init(11)
    with pytest.raises(psycopg.errors.CheckViolation), q.connect() as db:
        db.execute("UPDATE budget SET capacity=-1")
