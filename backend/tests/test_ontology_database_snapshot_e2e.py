"""Live PostgreSQL end-to-end tests for approved database snapshot ingestion.

The test fixture is intentionally destructive and refuses to run unless the
workflow supplies a dedicated loopback database named ontology_snapshot_test.
"""
from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, text
from sqlalchemy.engine import make_url

from app.db import session as db
from app.modules.ontology import (
    database_connector,
    ingestion_batches,
    mapping_execution,
    mapping_registry,
)
from app.modules.ontology.semantic import store


TENANT_ID = "tenant-snapshot-e2e"
PROFILE_NAME = "snapshot-test"


@pytest.fixture
def snapshot_runtime(monkeypatch):
    url = os.getenv("ONTOLOGY_SNAPSHOT_TEST_DATABASE_URL")
    if not url or os.getenv("TWIN_ALLOW_DESTRUCTIVE_TEST_DB") != "1":
        pytest.skip("requires the explicitly designated disposable snapshot test database")
    parsed = make_url(url)
    if parsed.host not in {"127.0.0.1", "localhost"} or parsed.database != "ontology_snapshot_test":
        pytest.fail("refusing destructive snapshot E2E outside loopback ontology_snapshot_test")

    engine = create_engine(url, pool_pre_ping=True)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP SCHEMA IF EXISTS ontology CASCADE")
            conn.exec_driver_sql("CREATE SCHEMA ontology")
            # The published ontology registry is part of db/init/02_knowledge_ontology.sql,
            # not semantic/schema.sql. This fixture initializes only the ontology slice,
            # so reproduce the base registry contract used by OntologyService.
            conn.exec_driver_sql("""
                CREATE TABLE ontology.ontology_versions (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    version varchar(50) NOT NULL UNIQUE,
                    schema_uri text,
                    schema_content jsonb NOT NULL,
                    status varchar(30) DEFAULT 'draft',
                    created_at timestamptz DEFAULT now()
                )
            """)
            conn.exec_driver_sql("""
                INSERT INTO ontology.ontology_versions (version, schema_content, status)
                VALUES ('v1.0.0', '{}'::jsonb, 'published')
                ON CONFLICT (version) DO NOTHING
            """)
            # Simulate the pre-migration table shape used by existing installations.
            conn.exec_driver_sql("""
                CREATE TABLE ontology.entity_instances (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    tenant_id text NOT NULL DEFAULT 'default',
                    space_id text NOT NULL DEFAULT 'default',
                    type_name text NOT NULL,
                    canonical_name text NOT NULL,
                    properties jsonb NOT NULL DEFAULT '{}'::jsonb,
                    source_fact_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
                    ontology_version text NOT NULL DEFAULT 'v1.0.0',
                    valid_from timestamptz,
                    valid_to timestamptz,
                    status text NOT NULL DEFAULT 'active',
                    created_by text NOT NULL DEFAULT 'system',
                    created_at timestamptz NOT NULL DEFAULT now()
                )
            """)
        store.ensure_schema()
        mapping_execution.ensure_schema()
        ingestion_batches.ensure_schema()
        updated_at = db.fetch_one("""
            SELECT count(*) AS n FROM information_schema.columns
            WHERE table_schema='ontology' AND table_name='entity_instances'
              AND column_name='updated_at'
        """)
        assert int(updated_at["n"]) == 1
        yield engine, url
    finally:
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql("DROP SCHEMA IF EXISTS ontology CASCADE")
        finally:
            engine.dispose()


def _create_source_table(engine, rows):
    table_name = f"twin_snapshot_customers_{uuid.uuid4().hex[:12]}"
    table = Table(
        table_name,
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("full_name", String(120), nullable=True),
        Column("department", String(80), nullable=True),
        schema="public",
    )
    table.create(engine)
    if rows:
        with engine.begin() as conn:
            conn.execute(table.insert(), rows)
    return table_name, table


def _configure_profile(monkeypatch, database_url, table_name):
    monkeypatch.setenv("POSTGRES_TEST_URL", database_url)
    monkeypatch.setenv(database_connector._PROFILE_ENV, json.dumps({
        PROFILE_NAME: {
            "label": "Disposable PostgreSQL snapshot E2E",
            "url_env": "POSTGRES_TEST_URL",
            "dialect": "postgresql",
            "tenant_ids": [TENANT_ID],
            "schemas": ["public"],
            "tables": [f"public.{table_name}"],
        }
    }))


def _approved_mapping(table_name):
    schema = {
        "schema_version": "snapshot-e2e-schema-1",
        "ontology_version": "snapshot-e2e-ontology-1",
        "entity_types": {
            "Customer": {
                "attributes": [
                    {"name": "full_name", "range": "string", "required": True},
                    {"name": "department", "range": "string", "required": False},
                ]
            }
        },
        "relation_types": {},
    }
    mapping = mapping_registry.create_version(
        tenant_id=TENANT_ID,
        name="snapshot-e2e-customer-map",
        definition={
            "ontology_schema": schema,
            "mappings": [{
                "table": table_name,
                "class": "Customer",
                "entity_type": "Customer",
                "primary_key": ["id"],
                "attributes": {
                    "full_name": "full_name",
                    "department": "department",
                },
            }],
        },
        schema_version=schema["schema_version"],
        ontology_version=schema["ontology_version"],
        created_by="snapshot-e2e-test",
    )
    approved = mapping_registry.approve(
        mapping["id"], tenant_id=TENANT_ID, approved_by="human-reviewer"
    )
    assert approved and approved["status"] == "approved"
    return mapping["id"]


def _snapshot(engine, mapping_id, table_name, snapshot_id, *, batch_size=1,
              reconcile_missing=False):
    return ingestion_batches.execute_approved_database_snapshot(
        tenant_id=TENANT_ID,
        mapping_set_id=mapping_id,
        profile_name=PROFILE_NAME,
        schema_name="public",
        table_name=table_name,
        primary_key="id",
        snapshot_id=snapshot_id,
        actor="snapshot-e2e-test",
        batch_size=batch_size,
        reconcile_missing=reconcile_missing,
    )


def _rows(engine, sql, params=None):
    with engine.connect() as conn:
        return [dict(row._mapping) for row in conn.execute(text(sql), params or {})]


def _count(engine, sql, params=None):
    rows = _rows(engine, sql, params)
    return int(rows[0]["n"])


def _json_value(value):
    return json.loads(value) if isinstance(value, str) else value


def test_postgres_snapshot_upsert_replay_lineage_and_safe_reconciliation(
    snapshot_runtime, monkeypatch
):
    engine, database_url = snapshot_runtime
    table_name, source_table = _create_source_table(engine, [
        {"id": 1, "full_name": "Alice", "department": "Engineering"},
        {"id": 2, "full_name": "Bob", "department": "Operations"},
    ])
    try:
        _configure_profile(monkeypatch, database_url, table_name)
        mapping_id = _approved_mapping(table_name)

        first = _snapshot(engine, mapping_id, table_name, "snapshot-1", batch_size=1)
        assert first["status"] == "succeeded"
        assert first["rows_received"] == 2
        assert first["batches"] == 2
        assert first["physical_deletes_performed"] == 0

        instances = _rows(engine, """
            SELECT id::text AS id, properties, updated_at
            FROM ontology.entity_instances
            WHERE tenant_id=:tenant AND type_name='Customer'
        """, {"tenant": TENANT_ID})
        assert len(instances) == 2
        by_name = {_json_value(row["properties"])["full_name"]: row for row in instances}
        alice_id = by_name["Alice"]["id"]
        bob_id = by_name["Bob"]["id"]

        record_namespace = f"db:{PROFILE_NAME}:public:{table_name}"
        source_records = _rows(engine, """
            SELECT source_record_id, instance_id::text AS instance_id, source_active
            FROM ontology.dataset_source_records
            WHERE tenant_id=:tenant AND source_namespace=:namespace
            ORDER BY source_record_id
        """, {"tenant": TENANT_ID, "namespace": record_namespace})
        assert [(row["source_record_id"], row["instance_id"]) for row in source_records] == [
            ("1", alice_id), ("2", bob_id)
        ]

        alice_lineage = mapping_execution.get_instance_lineage(alice_id, tenant_id=TENANT_ID)
        assert {(item["property_name"], item["source_column"]) for item in alice_lineage} == {
            ("full_name", "full_name"),
            ("department", "department"),
        }
        assert all(item["mapping_set_id"] == mapping_id for item in alice_lineage)
        assert all(item["ontology_version"] == "snapshot-e2e-ontology-1" for item in alice_lineage)

        checkpoint_count = _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_ingestion_checkpoints
            WHERE tenant_id=:tenant AND status='succeeded'
        """, {"tenant": TENANT_ID})
        assert checkpoint_count == 2
        run_count_before_replay = _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_ingestion_runs WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID})

        replay = _snapshot(engine, mapping_id, table_name, "snapshot-1", batch_size=1)
        assert all(item.get("resumed") is True for item in replay["runs"])
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.entity_instances
            WHERE tenant_id=:tenant AND type_name='Customer'
        """, {"tenant": TENANT_ID}) == 2
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_ingestion_runs WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID}) == run_count_before_replay

        # A completed snapshot ID is immutable: changed batch content must be rejected.
        with engine.begin() as conn:
            conn.execute(source_table.update().where(source_table.c.id == 1).values(
                full_name="Alice Updated", department="Sales"
            ))
        with pytest.raises(ValueError, match="批次内容发生变化"):
            _snapshot(engine, mapping_id, table_name, "snapshot-1", batch_size=1)

        # A new snapshot ID performs an in-place upsert, retaining the ontology instance ID.
        with engine.begin() as conn:
            conn.execute(text("""
                UPDATE ontology.entity_instances
                SET updated_at=TIMESTAMPTZ '2000-01-01 00:00:00+00'
                WHERE id=CAST(:id AS uuid)
            """), {"id": alice_id})
        second = _snapshot(engine, mapping_id, table_name, "snapshot-2", batch_size=1)
        assert second["status"] == "succeeded"
        updated = _rows(engine, """
            SELECT id::text AS id, properties, updated_at
            FROM ontology.entity_instances WHERE id=CAST(:id AS uuid)
        """, {"id": alice_id})[0]
        assert updated["id"] == alice_id
        assert _json_value(updated["properties"])["full_name"] == "Alice Updated"
        assert updated["updated_at"].year > 2000
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.entity_instances
            WHERE tenant_id=:tenant AND type_name='Customer'
        """, {"tenant": TENANT_ID}) == 2
        assert len(mapping_execution.get_instance_lineage(alice_id, tenant_id=TENANT_ID)) == 4

        # Missing-record reconciliation is explicit opt-in and only soft-deactivates.
        with engine.begin() as conn:
            conn.execute(source_table.delete().where(source_table.c.id == 1))
        third = _snapshot(
            engine, mapping_id, table_name, "snapshot-3",
            batch_size=1, reconcile_missing=True,
        )
        assert third["source_records_marked_inactive"] == 1
        states = _rows(engine, """
            SELECT source_record_id, source_active
            FROM ontology.dataset_source_records
            WHERE tenant_id=:tenant AND source_namespace=:namespace
            ORDER BY source_record_id
        """, {"tenant": TENANT_ID, "namespace": record_namespace})
        assert states == [
            {"source_record_id": "1", "source_active": False},
            {"source_record_id": "2", "source_active": True},
        ]
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.entity_instances
            WHERE tenant_id=:tenant AND type_name='Customer'
        """, {"tenant": TENANT_ID}) == 2

        # An empty snapshot can never deactivate the remaining source records.
        with engine.begin() as conn:
            conn.execute(source_table.delete())
        with pytest.raises(ValueError, match="空快照"):
            _snapshot(
                engine, mapping_id, table_name, "snapshot-empty",
                batch_size=1, reconcile_missing=True,
            )
        states_after_empty = _rows(engine, """
            SELECT source_record_id, source_active
            FROM ontology.dataset_source_records
            WHERE tenant_id=:tenant AND source_namespace=:namespace
            ORDER BY source_record_id
        """, {"tenant": TENANT_ID, "namespace": record_namespace})
        assert states_after_empty == [
            {"source_record_id": "1", "source_active": False},
            {"source_record_id": "2", "source_active": True},
        ]
    finally:
        source_table.drop(engine, checkfirst=True)


def test_postgres_snapshot_batch_rolls_back_and_recovers_failed_checkpoint(
    snapshot_runtime, monkeypatch
):
    engine, database_url = snapshot_runtime
    table_name, source_table = _create_source_table(engine, [
        {"id": 1, "full_name": "Carol", "department": "Finance"},
        {"id": 2, "full_name": "Dylan", "department": "Legal"},
    ])
    try:
        _configure_profile(monkeypatch, database_url, table_name)
        mapping_id = _approved_mapping(table_name)
        original_write = mapping_execution.OntologyService.write_instance
        calls = {"count": 0}

        def fail_on_second_write(service, payload):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("simulated transient write failure")
            return original_write(service, payload)

        monkeypatch.setattr(
            mapping_execution.OntologyService, "write_instance", fail_on_second_write
        )
        with pytest.raises(RuntimeError, match="simulated transient write failure"):
            _snapshot(
                engine, mapping_id, table_name, "snapshot-recovery",
                batch_size=2,
            )

        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.entity_instances WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID}) == 0
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_source_records WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID}) == 0
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_ingestion_records WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID}) == 0
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_field_lineage WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID}) == 0
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_ingestion_runs
            WHERE tenant_id=:tenant AND status='failed'
        """, {"tenant": TENANT_ID}) == 1

        failed_checkpoint = _rows(engine, """
            SELECT status, error FROM ontology.dataset_ingestion_checkpoints
            WHERE tenant_id=:tenant AND snapshot_id=:snapshot
        """, {"tenant": TENANT_ID, "snapshot": f"snapshot-recovery:{table_name}"})[0]
        assert failed_checkpoint["status"] == "failed"
        assert "simulated transient write failure" in str(failed_checkpoint["error"])

        # Retry the exact immutable source snapshot; the failed checkpoint is replayable.
        monkeypatch.setattr(
            mapping_execution.OntologyService, "write_instance", original_write
        )
        recovered = _snapshot(
            engine, mapping_id, table_name, "snapshot-recovery", batch_size=2
        )
        assert recovered["status"] == "succeeded"
        checkpoint = _rows(engine, """
            SELECT status, run_id::text AS run_id
            FROM ontology.dataset_ingestion_checkpoints
            WHERE tenant_id=:tenant AND snapshot_id=:snapshot
        """, {"tenant": TENANT_ID, "snapshot": f"snapshot-recovery:{table_name}"})[0]
        assert checkpoint["status"] == "succeeded"
        assert checkpoint["run_id"]
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.entity_instances WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID}) == 2
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_source_records WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID}) == 2
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_field_lineage WHERE tenant_id=:tenant
        """, {"tenant": TENANT_ID}) == 4
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_ingestion_runs
            WHERE tenant_id=:tenant AND status='failed'
        """, {"tenant": TENANT_ID}) == 1
        assert _count(engine, """
            SELECT count(*) AS n FROM ontology.dataset_ingestion_runs
            WHERE tenant_id=:tenant AND status='succeeded'
        """, {"tenant": TENANT_ID}) == 1
    finally:
        source_table.drop(engine, checkfirst=True)
