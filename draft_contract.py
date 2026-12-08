import json
from pathlib import Path
from jsonschema import Draft202012Validator


def draft_template(meta, sample, diagnosis):
    return {
        **{k: sample[k] for k in ("evaluation_mode", "diff_sha256", "diff_source", "input_spec") if k in sample},
        "schema_version": "hitl_regression_draft_v1", "draft_status": "draft_pending_promotion",
        "scenario_id": sample["scenario_id"], "sample_role": sample["sample_role"],
        "repo_path": sample["repo_path"], "source_sha256": sample["source_sha256"],
        "expected": sample["expected"], "fault_mode": meta.get("fault_mode", "none"),
        "origin_repo_git_commit": meta.get("origin_repo_git_commit"),
        "source_run_timestamp": meta.get("timestamp"),
        "first_divergence_stage": diagnosis.get("first_divergence_stage"),
        "failed_assertion_ids": diagnosis.get("failed_assertion_ids", []),
    }


def validate_draft(draft):
    schema = json.loads(Path(__file__).with_name("draft.schema.json").read_text(encoding="utf-8"))
    errors = list(Draft202012Validator(schema).iter_errors(draft))
    if errors:
        raise ValueError(errors[0].message)


def validate_replay(draft, samples):
    validate_draft(draft)
    sample = next((s for s in samples if s["scenario_id"] == draft["scenario_id"]), None)
    if sample is None or sample["source_sha256"] != draft["source_sha256"]:
        raise ValueError("场景或源码 SHA-256 不匹配")
    old, current = draft["expected"], sample["expected"]
    changed = {k for k in old.keys() | current.keys() if old.get(k) != current.get(k)}
    new = bool(changed - {"business_expectation", "description", "reason"})
    return {"evaluation": "new_evaluation" if new else "replay",
            "notice": "核心判定变更" if new else ("说明文案变更" if changed else ""),
            "human_verdict": None if new else draft["human_verdict"],
            "human_reason": None if new else draft["human_reason"]}
