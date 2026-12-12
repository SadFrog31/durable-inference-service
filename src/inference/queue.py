import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)


def init(capacity):
    with connect() as db:
        db.execute(Path(__file__).with_name("schema.sql").read_text())
        db.execute(
            "INSERT INTO budget(capacity) VALUES (%s) ON CONFLICT DO NOTHING",
            (capacity,),
        )
        if db.execute("SELECT capacity FROM budget").fetchone()["capacity"] != capacity:
            raise ValueError("budget already initialized with another capacity")
