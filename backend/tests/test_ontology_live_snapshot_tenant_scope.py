"""Tenant boundary regression tests for live ontology snapshots."""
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
    monkeypatch.setattr(
        live_snapshot.db, "fetch_one",
        lambda sql, params=None: {"f": None, "r": 1},
    )

    snapshot = live_snapshot.build(tenant_id="tenant-a")

    assert snapshot["tenant_id"] == "tenant-a"
    assert snapshot["counts"]["entities"] == 1
    assert snapshot["counts"]["relations"] == 1
    assert len(calls) == 3

    for sql, params in calls:
        assert "tenant_id = :t" in sql
        assert params["t"] == "tenant-a"

    stamp_sql = []
    # The snapshot fingerprint must not include another tenant's relation count.
    def fetch_one(sql, params=None):
        stamp_sql.append((sql, params or {}))
        return {"f": None, "r": 1}

    monkeypatch.setattr(live_snapshot.db, "fetch_one", fetch_one)
    live_snapshot.build(tenant_id="tenant-a")
    assert "tenant_id=:t" in stamp_sql[0][0]
    assert stamp_sql[0][1] == {"t": "tenant-a"}
