"""Tenant boundary and fail-closed policy regression tests for live snapshots."""
import pytest

from app.modules.ontology import live_snapshot


def test_live_snapshot_scopes_entities_relations_and_facts_to_tenant(monkeypatch):
    calls = []

    def fetch_all(sql, params=None):
        calls.append((sql, params or {}))
        if "FROM ontology.entities" in sql:
            return [{"id": "entity-a", "entity_type": "Person", "canonical_name": "A"}]
        if "FROM knowledge.facts" in sql:
            return []
        if "FROM ontology.relations" in sql:
            return [{"source": "entity-a", "target": "entity-b",
                     "type": "REPORTS_TO", "ev": None, "fact_id": None}]
        raise AssertionError(f"Unexpected query: {sql}")

    monkeypatch.setattr(live_snapshot.db, "fetch_all", fetch_all)
    monkeypatch.setattr(live_snapshot.db, "fetch_one", lambda sql, params=None: {"f": None, "r": 1})

    snapshot = live_snapshot.build(tenant_id="tenant-a")

    assert snapshot["tenant_id"] == "tenant-a"
    assert snapshot["counts"]["entities"] == 1
    assert snapshot["counts"]["relations"] == 1
    assert len(calls) == 3

    for sql, params in calls:
        assert "tenant_id = :t" in sql
        assert params["t"] == "tenant-a"

    stamp_sql = []
    def fetch_one(sql, params=None):
        stamp_sql.append((sql, params or {}))
        return {"f": None, "r": 1}

    monkeypatch.setattr(live_snapshot.db, "fetch_one", fetch_one)
    live_snapshot.build(tenant_id="tenant-a")
    assert "tenant_id=:t" in stamp_sql[0][0]
    assert stamp_sql[0][1] == {"t": "tenant-a"}


def test_policy_failure_fails_closed_without_returning_snapshot(monkeypatch):
    from app import policy

    def denied_by_error(rows, principal):
        raise ValueError("policy backend unavailable")

    monkeypatch.setattr(policy, "filter_rows", denied_by_error)
    monkeypatch.setattr(
        live_snapshot.db, "fetch_all",
        lambda sql, params=None: ([{"id": "secret", "subject_id": "s", "predicate": "p",
                                    "object_value": {"value": "secret"}, "status": "active"}]
                                  if "FROM knowledge.facts" in sql else []),
    )
    monkeypatch.setattr(live_snapshot.db, "fetch_one", lambda *args, **kwargs: {"f": None, "r": 0})

    with pytest.raises(RuntimeError, match="principal policy evaluation failed"):
        live_snapshot.build(tenant_id="tenant-a", principal={"subject_id": "user-a"})
