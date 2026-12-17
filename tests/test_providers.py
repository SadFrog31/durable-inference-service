import psycopg
import pytest

from inference import queue as q


def test_openai_provider_accepted_and_schema_idempotent(database):
    q.init(10)  # second application of schema.sql in this schema
    jid = q.submit("o1", "synthetic", provider="openai", model="m", ceiling=50)
    assert q.inspect(jid)["provider"] == "openai"


def test_unknown_provider_rejected(database):
    with pytest.raises(psycopg.errors.CheckViolation):
        q.submit("o2", "synthetic", provider="other", model="m", ceiling=100)


def test_openai_requires_positive_ceiling(database):
    with pytest.raises(ValueError):
        q.submit("o3", "synthetic", provider="openai", model="m", ceiling=0)


def test_upgrades_old_provider_constraint(database):
    with q.connect() as db:
        db.execute("ALTER TABLE jobs DROP CONSTRAINT jobs_provider_check")
        db.execute(
            "ALTER TABLE jobs ADD CONSTRAINT jobs_provider_check"
            " CHECK (provider IN ('fake', 'ollama'))"
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        q.submit("o4", "synthetic", provider="openai", model="m", ceiling=100)
    q.init(10)
    assert q.submit("o5", "synthetic", provider="openai", model="m", ceiling=100)
