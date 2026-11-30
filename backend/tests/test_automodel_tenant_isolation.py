"""Regression tests for tenant isolation in the Automodel job cache."""
import pytest

from app.modules.ontology.automodel import jobs


def _job(job_id: str, source: str, status: str = "ready_to_publish") -> dict:
    return {"id": job_id, "source": source, "source_kind": "file", "status": status, "stages": {}}


def test_memory_cache_lookup_is_tenant_scoped(monkeypatch):
    monkeypatch.setattr(jobs, "ensure_schema", lambda: False)
    jobs._MEM.clear()
    jobs.save(_job("same-id", "tenant-a-source"), tenant="tenant-a")
    jobs.save(_job("same-id", "tenant-b-source"), tenant="tenant-b")

    assert jobs.get("same-id", "tenant-a")["source"] == "tenant-a-source"
    assert jobs.get("same-id", "tenant-b")["source"] == "tenant-b-source"
    assert jobs.get("same-id", "tenant-c") is None


def test_memory_fallback_listing_is_tenant_scoped(monkeypatch):
    monkeypatch.setattr(jobs, "ensure_schema", lambda: False)
    jobs._MEM.clear()
    jobs.save(_job("a-1", "a-source"), tenant="tenant-a")
    jobs.save(_job("b-1", "b-source"), tenant="tenant-b")
    jobs.save(_job("a-2", "a-source-2"), tenant="tenant-a")

    assert {row["id"] for row in jobs.listing("tenant-a")} == {"a-1", "a-2"}
    assert {row["id"] for row in jobs.listing("tenant-b")} == {"b-1"}
    assert jobs.listing("tenant-c") == []


def test_persistent_upsert_caches_only_after_atomic_same_tenant_confirmation(monkeypatch):
    class FakeDB:
        def __init__(self):
            self.sql = ""
            self.params = None

        def fetch_one(self, sql, params=None):
            self.sql = sql
            self.params = params
            return {"id": "persisted-id", "tenant_id": "tenant-a"}

        def execute(self, sql, params=None):
            raise AssertionError("job upsert must use INSERT ... RETURNING")

    db = FakeDB()
    monkeypatch.setattr(jobs, "_db", lambda: db)
    monkeypatch.setattr(jobs, "ensure_schema", lambda: True)
    jobs._MEM.clear()

    jobs.save(_job("persisted-id", "source"), tenant="tenant-a")

    assert "INSERT INTO ontology.automodel_jobs" in db.sql
    assert "ON CONFLICT (id) DO UPDATE" in db.sql
    assert "WHERE ontology.automodel_jobs.tenant_id=EXCLUDED.tenant_id" in db.sql
    assert "RETURNING id, tenant_id" in db.sql
    assert db.params["t"] == "tenant-a"
    assert ("tenant-a", "persisted-id") in jobs._MEM


def test_concurrent_cross_tenant_id_collision_does_not_poison_cache(monkeypatch):
    class FakeDB:
        def __init__(self):
            self.sql = ""

        def fetch_one(self, sql, params=None):
            self.sql = sql
            # PostgreSQL's ON CONFLICT ... WHERE rejects the conflicting owner and
            # therefore returns no row. This models the race after both callers
            # would have observed an empty table in a SELECT-then-upsert design.
            return None

        def execute(self, sql, params=None):
            raise AssertionError("job upsert must use INSERT ... RETURNING")

    db = FakeDB()
    monkeypatch.setattr(jobs, "_db", lambda: db)
    monkeypatch.setattr(jobs, "ensure_schema", lambda: True)
    jobs._MEM.clear()

    with pytest.raises(PermissionError, match="another tenant"):
        jobs.save(_job("shared-id", "attacker-source"), tenant="tenant-b")

    assert "RETURNING id, tenant_id" in db.sql
    assert ("tenant-b", "shared-id") not in jobs._MEM


def test_persistent_upsert_rejects_unexpected_tenant_in_returning_row(monkeypatch):
    class FakeDB:
        def fetch_one(self, sql, params=None):
            return {"id": "shared-id", "tenant_id": "tenant-a"}

    monkeypatch.setattr(jobs, "_db", lambda: FakeDB())
    monkeypatch.setattr(jobs, "ensure_schema", lambda: True)
    jobs._MEM.clear()

    with pytest.raises(PermissionError, match="another tenant"):
        jobs.save(_job("shared-id", "attacker-source"), tenant="tenant-b")

    assert ("tenant-b", "shared-id") not in jobs._MEM


def test_get_fresh_bypasses_cache_and_refreshes_authoritative_tenant_job(monkeypatch):
    stale = _job("fresh-id", "stale-source", status="ready_to_publish")
    jobs._MEM.clear()
    jobs._MEM[("tenant-a", "fresh-id")] = stale

    persisted = {
        "id": "fresh-id",
        "source_id": "database-source",
        "source_kind": "database",
        "source_ref": {},
        "status": "needs_review",
        "schema_version": "v2",
        "published_by": None,
        "error": None,
        "artifact": {
            "issues": [{"level": "error", "code": "LATEST_MAPPING_ERROR"}],
            "draft": {"review": [{"kind": "attribute", "ref": "email"}]},
            "materialized": {"data_scope": "discovery_sample",
                             "stats": {"entities": 1, "facts": 1, "dangling": 0},
                             "errors": [], "dangling": []},
        },
    }

    class FakeDB:
        def __init__(self):
            self.sql = ""
            self.params = None

        def fetch_one(self, sql, params=None):
            self.sql = sql
            self.params = params
            return persisted

    db = FakeDB()
    monkeypatch.setattr(jobs, "_db", lambda: db)
    monkeypatch.setattr(jobs, "ensure_schema", lambda: True)

    fresh = jobs.get_fresh("fresh-id", tenant="tenant-a")

    assert fresh is not stale
    assert fresh["source"] == "database-source"
    assert fresh["issues"][0]["code"] == "LATEST_MAPPING_ERROR"
    assert fresh["materialized"]["data_scope"] == "discovery_sample"
    assert "id=:i AND tenant_id=:t" in db.sql
    assert db.params == {"i": "fresh-id", "t": "tenant-a"}
    assert jobs._MEM[("tenant-a", "fresh-id")] is fresh
    assert jobs.get("fresh-id", tenant="tenant-a") is fresh


def test_get_fresh_evicts_stale_cache_when_tenant_scoped_database_lookup_misses(monkeypatch):
    stale = _job("missing-id", "stale-source")
    jobs._MEM.clear()
    jobs._MEM[("tenant-a", "missing-id")] = stale

    class FakeDB:
        def fetch_one(self, sql, params=None):
            assert "id=:i AND tenant_id=:t" in sql
            assert params == {"i": "missing-id", "t": "tenant-a"}
            return None

    monkeypatch.setattr(jobs, "_db", lambda: FakeDB())
    monkeypatch.setattr(jobs, "ensure_schema", lambda: True)

    assert jobs.get_fresh("missing-id", tenant="tenant-a") is None
    assert ("tenant-a", "missing-id") not in jobs._MEM


def test_slim_job_persists_release_gate_preview_scope():
    job = {
        "materialized": {
            "data_scope": "discovery_sample",
            "stats": {"entities": 2, "facts": 3, "dangling": 0},
            "errors": [],
            "dangling": [],
        }
    }

    stored = jobs._slim(job)

    assert stored["materialized"]["data_scope"] == "discovery_sample"
    assert stored["materialized"]["stats"]["entities"] == 2
