"""Regression tests for tenant isolation, release gate, and review audit."""
import pytest

from app.modules.ontology.automodel import jobs, pipeline, release_gate


def _valid_job():
    return {
        "id": "job-1",
        "status": "ready_to_publish",
        "draft": {
            "schema_version": "v1",
            "schema": {
                "entity_types": {"Person": {}},
                "relation_types": {},
                "attributes": {},
            },
            "review": [],
            "inferences": [],
            "class_map": {},
        },
        "contract": {"mappings": [{"table": "people", "class": "Person", "id": "people:{id}"}]},
        "issues": [],
        "materialized": {"data_scope": "discovery_sample", "entities": [], "facts": [],
                         "stats": {"entities": 1, "facts": 0, "dangling": 0},
                         "errors": [], "dangling": []},
        "metrics": {"metrics": {}},
    }


def test_in_memory_job_cache_is_tenant_scoped(monkeypatch):
    jobs._MEM.clear()
    monkeypatch.setattr(jobs, "ensure_schema", lambda: False)
    tenant_a = {"id": "same-job", "source": "a", "status": "ready", "stages": {}}
    tenant_b = {"id": "same-job", "source": "b", "status": "ready", "stages": {}}
    jobs.save(tenant_a, tenant="tenant-a")
    jobs.save(tenant_b, tenant="tenant-b")
    assert jobs.get("same-job", tenant="tenant-a") is tenant_a
    assert jobs.get("same-job", tenant="tenant-b") is tenant_b
    assert [x["id"] for x in jobs.listing(tenant="tenant-a")] == ["same-job"]
    assert [x["id"] for x in jobs.listing(tenant="tenant-b")] == ["same-job"]


def test_release_gate_blocks_contract_review_and_data_integrity():
    job = _valid_job()
    job["issues"] = [{"level": "error", "code": "BAD_MAPPING"}]
    job["draft"]["review"] = [{"kind": "attribute", "ref": "name"}]
    job["materialized"]["dangling"] = [{"relation": "works_at"}]
    report = release_gate.evaluate(job)
    assert not report["ready"]
    assert {x["code"] for x in report["blockers"]} >= {
        "MAPPING_CONTRACT_ERRORS", "HUMAN_REVIEW_PENDING", "DANGLING_REFERENCES"
    }
    with pytest.raises(ValueError, match="发布门禁未通过"):
        release_gate.assert_publishable(job)


def test_release_gate_blocks_unresolved_task_review_state():
    job = _valid_job()
    job["status"] = "needs_review"
    job["draft"]["review"] = [{"kind": "attribute", "ref": "email"}]
    report = release_gate.evaluate(job)
    assert report["ready"] is False
    assert "HUMAN_REVIEW_PENDING" in {x["code"] for x in report["blockers"]}


def test_release_gate_rejects_non_discovery_preview_and_incomplete_stats():
    job = _valid_job()
    job["materialized"]["data_scope"] = "production"
    report = release_gate.evaluate(job)
    assert report["ready"] is False
    assert "PREVIEW_SCOPE_INVALID" in {x["code"] for x in report["blockers"]}

    job = _valid_job()
    job["materialized"].pop("stats")
    report = release_gate.evaluate(job)
    assert report["ready"] is False
    assert "PREVIEW_INCOMPLETE" in {x["code"] for x in report["blockers"]}


def test_release_gate_uses_persisted_dangling_count_even_without_detail_rows():
    job = _valid_job()
    job["materialized"]["stats"]["dangling"] = 3
    report = release_gate.evaluate(job)
    assert report["ready"] is False
    finding = next(x for x in report["blockers"] if x["code"] == "DANGLING_REFERENCES")
    assert finding["count"] == 3


def test_release_gate_can_require_cq_acceptance():
    job = _valid_job()
    assert release_gate.evaluate(job)["ready"]
    assert not release_gate.evaluate(job, require_cq=True)["ready"]
    job["cq_results"] = {"accuracy": 0.99, "failed": 0}
    assert release_gate.evaluate(job, require_cq=True)["ready"]
    job["cq_results"] = {"accuracy": 0.80, "failed": 2}
    assert not release_gate.evaluate(job, require_cq=True)["ready"]
    job["cq_results"] = {"accuracy": 0.90, "items": [{"pass": True}, {"pass": False}]}
    assert not release_gate.evaluate(job, require_cq=True)["ready"]


def test_review_rejects_unknown_actions_and_records_audit():
    job = _valid_job()
    job["draft"]["schema"]["attributes"]["name"] = {"owner": "Person"}
    with pytest.raises(ValueError, match="不支持的审核动作"):
        pipeline.apply_review(job, [{"kind": "attribute", "ref": "name", "action": "ignore"}])
    pipeline.apply_review(job, [{"kind": "attribute", "ref": "name", "action": "accept",
                                 "comment": "业务确认"}], actor="reviewer-1")
    assert job["change_set"][-1]["actor"] == "reviewer-1"
    assert job["change_set"][-1]["target_ref"] == "name"
    assert job["change_set"][-1]["comment"] == "业务确认"


def test_release_gate_treats_modeling_warnings_as_advisory():
    job = _valid_job()
    job["standards_report"] = {
        "status": "warning",
        "policy": {"warnings_require_review": False},
        "findings": [{"code": "MISSING_DESCRIPTION", "severity": "warning",
                      "message": "对象缺少业务描述"}],
    }
    report = release_gate.evaluate(job)
    assert report["state"] == "READY"
    assert report["ready"]
    assert report["blockers"] == []
    assert "MISSING_DESCRIPTION" in {x["code"] for x in report["warnings"]}


def test_publish_reloads_persisted_job_before_release_gate(monkeypatch):
    from app.modules.ontology.automodel import publish

    cached = _valid_job()
    persisted = _valid_job()
    persisted["issues"] = [{"level": "error", "code": "STALE_MAPPING_ERROR"}]
    monkeypatch.setattr(jobs, "get_fresh", lambda job_id, tenant: persisted)
    monkeypatch.setattr(
        publish, "publish_schema",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("blocked job must not publish")),
    )

    with pytest.raises(ValueError, match="发布门禁未通过"):
        pipeline.approve_and_publish(cached, "owner", tenant="tenant-a")

    assert cached["issues"] == persisted["issues"]


def test_publish_fails_closed_when_authoritative_tenant_job_is_missing(monkeypatch):
    monkeypatch.setattr(jobs, "get_fresh", lambda job_id, tenant: None)
    with pytest.raises(ValueError, match="任务不存在或不属于当前租户"):
        pipeline.approve_and_publish(_valid_job(), "owner", tenant="tenant-a")


def test_partial_publish_retry_recovers_existing_version_without_republishing(monkeypatch):
    from app.modules.ontology.automodel import publish

    job = _valid_job()
    job["status"] = "publish_partial_failure"
    job["schema_version"] = "v2.0.1+hr.123456"
    monkeypatch.setattr(jobs, "get_fresh", lambda job_id, tenant: job)
    monkeypatch.setattr(release_gate, "assert_publishable", lambda *a, **k: {"ready": True})
    monkeypatch.setattr(publish, "recover_partial_publish", lambda *a, **k: {
        "published": True, "schema_version": "v2.0.1+hr.123456", "recovered": True,
    })
    monkeypatch.setattr(publish, "publish_schema",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not republish")))
    result = pipeline.approve_and_publish(job, "owner", tenant="tenant-a")
    assert result["recovered"] is True
    assert job["status"] == "published"
    assert job["publish_steps"]["completed"] is True



def test_chinese_business_object_name_does_not_block_ontology_publish_gate():
    from app.modules.ontology.semantic.standards import check_ontology_modeling_standards

    schema = {
        "entity_types": {
            "数据管理部人员": {
                "label": "数据管理部人员",
                "object_kind": "entity",
                "attributes": [{"name": "employee_no", "description": "工号",
                                "identifier": True, "range": "string"}],
                "identity_rules": [{"key_properties": ["employee_no"]}],
            }
        },
        "relation_types": {},
        "interfaces": {},
    }
    report = check_ontology_modeling_standards(schema)
    codes = {item["code"] for item in report["findings"]}
    assert "OBJECT_NAME_NOT_PASCAL_CASE" not in codes
    assert "OBJECT_NAME_LOCALIZED" in codes
    assert report["summary"]["errors"] == 0
    assert report["status"] in {"passed", "needs_review"}

    job = _valid_job()
    job["draft"]["schema"] = schema
    job["standards_report"] = report
    job["standards_review_acknowledged"] = True
    job["issues"] = [
        {"level": "info", "code": item["code"], "msg": item["message"]}
        for item in report["findings"] if item["severity"] == "info"
    ]
    gate = release_gate.evaluate(job)
    assert gate["ready"] is True



def test_auto_fix_naming_preserves_business_labels_and_mapping_references():
    from app.modules.ontology.automodel.auto_fix import auto_fix_naming
    from app.modules.ontology.semantic.standards import check_ontology_modeling_standards

    schema = {
        "entity_types": {
            "数据管理部人员": {
                "label": "数据管理部人员",
                "attributes": [{"name": "员工编号", "description": "工号",
                                "identifier": True, "range": "string"}],
                "title_property": "员工编号",
                "identity_rules": [{"key_properties": ["员工编号"]}],
                "backing_sources": [{"source_id": "hr", "table": "employees",
                                     "primary_key": "id",
                                     "property_mappings": {"employee_id": "员工编号"}}],
            }
        },
        "relation_types": {"隶属于": {"source": "数据管理部人员", "target": "数据管理部人员"}},
        "interfaces": {},
        "attributes": {},
    }
    report = auto_fix_naming(schema)
    assert report["count"] == 0
    obj = schema["entity_types"]["数据管理部人员"]
    assert obj["label"] == "数据管理部人员"
    assert "technical_name" not in obj
    assert obj["attributes"][0]["name"] == "员工编号"
    assert obj["title_property"] == "员工编号"
    assert obj["identity_rules"][0]["key_properties"] == ["员工编号"]
    assert obj["backing_sources"][0]["property_mappings"]["employee_id"] == "员工编号"
    assert list(schema["relation_types"]) == ["隶属于"]
    assert auto_fix_naming(schema)["count"] == 0
    standards = check_ontology_modeling_standards(schema)
    assert standards["summary"]["errors"] == 0
    assert standards["summary"]["info"] >= 2


def test_manual_technical_name_override_is_audited():
    job = _valid_job()
    job["draft"]["schema"]["entity_types"]["Person"] = {"label": "人员"}
    pipeline.apply_review(job, [{
        "kind": "class", "ref": "Person", "action": "accept",
        "technical_name": "EmployeePerson", "comment": "业务确认技术标识",
    }], actor="reviewer-1")
    assert job["draft"]["schema"]["entity_types"]["Person"]["technical_name"] == "EmployeePerson"
    assert job["change_set"][-1]["actor"] == "reviewer-1"



def test_release_gate_requires_acknowledgement_when_policy_demands_review():
    job = _valid_job()
    job["status"] = "needs_review"
    job["standards_report"] = {
        "policy": {"warnings_require_review": True},
        "findings": [{"code": "BUSINESS_RULE_WARNING", "severity": "warning",
                      "message": "业务规则需要确认"}],
    }

    report = release_gate.evaluate(job)
    assert report["ready"] is False
    assert "MODELING_STANDARDS_REVIEW_PENDING" in {x["code"] for x in report["blockers"]}

    job["standards_review_acknowledged"] = True
    assert release_gate.evaluate(job)["ready"] is True


def test_release_gate_rejects_empty_or_malformed_cq_result():
    job = _valid_job()
    job["cq_results"] = {}
    report = release_gate.evaluate(job, require_cq=True)
    assert report["ready"] is False
    assert "CQ_INVALID_RESULT" in {x["code"] for x in report["blockers"]}

    job["cq_results"] = {"accuracy": "0.99", "failed": 0}
    report = release_gate.evaluate(job, require_cq=True)
    assert report["ready"] is False
    assert "CQ_INVALID_RESULT" in {x["code"] for x in report["blockers"]}


def test_release_gate_derives_cq_metrics_from_items_and_checks_summary_consistency():
    job = _valid_job()
    job["cq_results"] = {"items": [{"pass": True}, {"pass": True}]}
    assert release_gate.evaluate(job, require_cq=True)["ready"] is True

    job["cq_results"] = {
        "failed": 0, "accuracy": 1.0,
        "items": [{"pass": True}, {"pass": False}],
    }
    report = release_gate.evaluate(job, require_cq=True)
    assert report["ready"] is False
    assert "CQ_INVALID_RESULT" in {x["code"] for x in report["blockers"]}
