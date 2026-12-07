# -*- coding: utf-8 -*-
"""
稳定性推演人在回路测试工作台开发自测套件 (tests/test_pilot_workbench.py)
验证：
1. 离线零网络运行与不依赖 sample_id/expected 的纯 Diff 判定；
2. 原仓 8 阶段真实穿过、正例进 B2A CONFIRMED、负例 B2 过滤且 B2A 未触发；
3. 三类人工可触发坏行为真实变红（exit code 1）并准确定位偏离阶段；
4. 按需测试助手（含 --no-assistant 非阻塞运行）与回归草稿导出复跑；
5. 一页本地复核 HTML 结构与元信息完整性。
"""
from __future__ import annotations

import json
from pathlib import Path
import socket
import sys

import pytest

PILOT_DIR = Path(__file__).resolve().parent.parent
if str(PILOT_DIR) not in sys.path:
    sys.path.insert(0, str(PILOT_DIR))

import pilot_runner
import test_assistant


EXPECTED_8_STAGES = [
    "B0_PREFLIGHT",
    "B1_INGESTION",
    "B1_5_TRIAGE",
    "B2_SCREENING",
    "B2A_ADVERSARIAL",
    "B3_CROSS_CHANGE",
    "B4_GATE",
    "B5_REPORT",
]


@pytest.fixture
def block_outbound_network(monkeypatch):
    """确认试点工具 100% 离线，禁止任何真实 socket 外连"""

    def _blocked_connect(*args, **kwargs):
        raise OSError("Network access blocked during offline pilot verification")

    monkeypatch.setattr(socket.socket, "connect", _blocked_connect)


def test_stub_ignores_sample_id_and_filename(block_outbound_network):
    samples = pilot_runner.load_pilot_samples(pilot_runner.DEFAULT_REPO_ROOT)
    pos_code = samples[0]["source_code"]
    neg_code = samples[1]["source_code"]

    stub = pilot_runner.OfflinePrimaryB2Stub(fault="none")
    pos_diff = pilot_runner.build_added_file_diff("custom/AnonymousA.kt", pos_code)
    neg_diff = pilot_runner.build_added_file_diff("custom/AnonymousB.kt", neg_code)

    pos_findings = stub.produce_candidate_findings(pos_diff, change_id="ANON-1", patchset="1")
    neg_findings = stub.produce_candidate_findings(neg_diff, change_id="ANON-2", patchset="1")

    assert len(pos_findings) == 1
    assert pos_findings[0].rule_id == "CR-1"
    assert pos_findings[0].evidence_refs[0].line == 35
    assert neg_findings == []


def test_baseline_pair_passes_and_traverses_real_stages(tmp_path: Path, block_outbound_network):
    out_dir = tmp_path / "baseline"
    exit_code, result = pilot_runner.run_pilot(
        repo_root=pilot_runner.DEFAULT_REPO_ROOT,
        output_dir=out_dir,
        scenario="all",
        fault="none",
        with_assistant=True,
    )

    assert exit_code == 0
    assert result["all_assertions_passed"] is True
    assert len(result["metadata"]["origin_repo_git_commit"]) == 40
    assert (out_dir / "run_result.json").is_file()
    assert (out_dir / "review.html").is_file()

    by_id = {s["scenario_id"]: s for s in result["scenarios"]}
    pos = by_id["OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS"]
    neg = by_id["OSS-ANDROIDX-SHARED-TRANSITION-001-GUARDED-NEG"]

    assert pos["stages"]["stages_actually_executed"] == EXPECTED_8_STAGES
    assert neg["stages"]["stages_actually_executed"] == EXPECTED_8_STAGES

    assert pos["stages"]["b1_5_triage"]["entered_b2"] is True
    assert pos["stages"]["b2_screening"]["hit_target"] is True
    assert pos["stages"]["b2a_adversarial"]["triggered"] is True
    assert pos["stages"]["b2a_adversarial"]["call_count"] == 1
    assert pos["stages"]["b2a_adversarial"]["proofs"][0]["verdict"] == "CONFIRMED"
    assert pos["stages"]["b4_gate"]["is_passed"] is False
    assert pos["stages"]["final_report"]["status"] == "BLOCKED"
    assert all(a["passed"] for a in pos["assertions"])

    assert neg["stages"]["b1_5_triage"]["entered_b2"] is True
    assert neg["stages"]["b2_screening"]["raw_count"] == 0
    assert neg["stages"]["b2_screening"]["verified_count"] == 0
    assert neg["stages"]["b2_screening"]["lock1_passed"] is True
    assert neg["stages"]["b2a_adversarial"]["triggered"] is False
    assert neg["stages"]["b2a_adversarial"]["call_count"] == 0
    assert neg["stages"]["b2a_adversarial"]["status_label"] == "正常未触发"
    assert neg["stages"]["b4_gate"]["is_passed"] is False
    assert neg["stages"]["final_report"]["status"] == "BLOCKED"
    assert all(a["passed"] for a in neg["assertions"])


def test_fault_b2a_false_reject_turns_red(tmp_path: Path, block_outbound_network):
    out_dir = tmp_path / "fault_b2a"
    exit_code, result = pilot_runner.run_pilot(
        repo_root=pilot_runner.DEFAULT_REPO_ROOT,
        output_dir=out_dir,
        scenario="all",
        fault="b2a_false_reject",
        with_assistant=True,
    )

    assert exit_code == 1
    assert result["all_assertions_passed"] is False

    by_id = {s["scenario_id"]: s for s in result["scenarios"]}
    pos = by_id["OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS"]
    assert pos["stages"]["b2_screening"]["hit_target"] is True
    assert pos["stages"]["b2a_adversarial"]["triggered"] is True
    assert pos["stages"]["b2a_adversarial"]["proofs"][0]["verdict"] == "REJECTED"

    failed_ids = [a["id"] for a in pos["assertions"] if not a["passed"]]
    assert "A3_pos_b2a_confirmed" in failed_ids
    assert pos["assistant"]["post_run_diagnosis"]["first_divergence_stage"] == "B2A_ADVERSARIAL"


def test_fault_b2_miss_positive_turns_red(tmp_path: Path, block_outbound_network):
    out_dir = tmp_path / "fault_b2_miss"
    exit_code, result = pilot_runner.run_pilot(
        repo_root=pilot_runner.DEFAULT_REPO_ROOT,
        output_dir=out_dir,
        scenario="VARIANT-POS",
        fault="b2_miss_positive",
        with_assistant=True,
    )

    assert exit_code == 1
    pos = result["scenarios"][0]
    assert pos["stages"]["b2_screening"]["hit_target"] is False
    assert pos["stages"]["b2_screening"]["missed_stage"].startswith("B2_SCREENING")
    assert pos["stages"]["b2a_adversarial"]["triggered"] is False
    assert pos["assistant"]["post_run_diagnosis"]["first_divergence_stage"] == "B2_SCREENING"


def test_fault_neg_false_positive_turns_red(tmp_path: Path, block_outbound_network):
    out_dir = tmp_path / "fault_neg_fp"
    exit_code, result = pilot_runner.run_pilot(
        repo_root=pilot_runner.DEFAULT_REPO_ROOT,
        output_dir=out_dir,
        scenario="GUARDED-NEG",
        fault="neg_false_positive",
        with_assistant=True,
    )

    assert exit_code == 1
    neg = result["scenarios"][0]
    failed_ids = {a["id"] for a in neg["assertions"] if not a["passed"]}
    proof = neg["stages"]["b2a_adversarial"]["proofs"][0]
    assert next(a["id"] for a in neg["assertions"] if not a["passed"]) == "A2_neg_raw_target_absent"
    assert proof["verdict"] == "REJECTED"
    assert proof["final_grade"] != proof["result_finding"]["final_grade"]
    assert proof["result_finding"]["final_grade"] == "low"
    assert proof["result_finding"]["review_status"] == "needs_review"
    assert "A2_neg_b2_filtered_cleanly" in failed_ids
    assert "A3_neg_b2a_explicit_untriggered" in failed_ids
    assert neg["stages"]["final_report"]["status"] == "BLOCKED"


def test_assistant_non_blocking_and_draft_replay_reproduces(tmp_path: Path, block_outbound_network):
    no_ast_dir = tmp_path / "no_ast"
    rc_no_ast = pilot_runner.main(["--no-assistant", "--output-dir", str(no_ast_dir)])
    assert rc_no_ast == 0
    no_ast_json = json.loads((no_ast_dir / "run_result.json").read_text(encoding="utf-8"))
    assert all(s["assistant"]["enabled"] is False for s in no_ast_json["scenarios"])

    fault_dir = tmp_path / "fault_src"
    rc_fault = pilot_runner.main(["--fault", "b2a_false_reject", "--output-dir", str(fault_dir)])
    assert rc_fault == 1

    draft_path = tmp_path / "draft.json"
    rc_draft = test_assistant.main(
        [
            "save-draft",
            "--input",
            str(fault_dir / "run_result.json"),
            "--scenario",
            "OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS",
            "--verdict",
            "不通过",
            "--reason",
            "B2A 错误推翻正例 CR-1",
            "--output",
            str(draft_path),
        ]
    )
    assert rc_draft == 0
    assert draft_path.is_file()

    replay_dir = tmp_path / "replay"
    rc_replay = pilot_runner.main(["--draft", str(draft_path), "--output-dir", str(replay_dir)])
    assert rc_replay == 1
    replay_json = json.loads((replay_dir / "run_result.json").read_text(encoding="utf-8"))
    assert replay_json["metadata"]["run_mode"] == "offline_draft_replay"
    assert replay_json["all_assertions_passed"] is False
    assert len(replay_json["scenarios"]) == 1
    assert replay_json["scenarios"][0]["scenario_id"] == "OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS"


def test_review_html_structure_and_folding(tmp_path: Path, block_outbound_network):
    out_dir = tmp_path / "html_check"
    exit_code, _ = pilot_runner.run_pilot(
        repo_root=pilot_runner.DEFAULT_REPO_ROOT,
        output_dir=out_dir,
        scenario="all",
        fault="none",
        with_assistant=True,
    )
    assert exit_code == 0

    html_text = (out_dir / "review.html").read_text(encoding="utf-8")
    for expected_token in (
        "B1.5 确定性分诊",
        "B2 初筛与 B2.5 物理锁",
        "B2A 异构对抗处置",
        "B4 关闸与最终报告",
        "未触发",
        "原仓 Git Commit",
        "有效模型标识",
        "运行模式",
        'value="通过"',
        'value="不通过"',
        'value="证据不足"',
        "保存为回归草稿 (JSON)",
        "function saveDraft",
        '<details class="assistant-details">',
    ):
        assert expected_token in html_text
    assert '<details class="assistant-details" open' not in html_text


def test_source_and_gate_provenance(tmp_path, block_outbound_network):
    code, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path)
    assert code == 0
    for record in result["scenarios"]:
        assert record["inspected_files"] == [record["repo_path"]]
        assert "Diff" in record["inspected_files_source"]
        items = record["stages"]["b4_gate"]["items"]
        assert len(items) == 7
        assert {i["name"] for i in items if i["source"] == "实际计算"} == {"strong_selfcheck"}
        assert sum(i["source"] == "前提未提供" for i in items) == 6
        calls = record["stages"]["b2_screening"]["calls"]
        assert len(calls) == 1 and calls[0]["duration_ms"] >= 0
    pos = result["scenarios"][0]
    assert pos["stages"]["b2a_adversarial"]["proofs"][0]["original_grade"] == "high"


@pytest.mark.parametrize("throws", [True, False])
def test_stage_error_or_missing_result(tmp_path, monkeypatch, throws):
    from pipeline.stages.b2a_adversarial import B2AAdversarialStage
    def broken(self, ctx, env, options):
        if throws:
            raise RuntimeError("probe-stage-error")
        return pilot_runner.StageOutcome.CONTINUE
    monkeypatch.setattr(B2AAdversarialStage, "execute", broken)
    code, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, scenario="VARIANT-POS")
    assert code == 2
    record = result["scenarios"][0]
    assert record["stages"]["b2a_adversarial"]["status_label"] == "运行异常/证据不足"
    if throws:
        event = record["stage_events"]["B2A_ADVERSARIAL"]
        assert event["state"] == "error" and "probe-stage-error" in event["error"]


def test_replay_validates_identity_and_changes(tmp_path, block_outbound_network):
    code, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, scenario="VARIANT-POS")
    assert code == 0
    path = tmp_path / "draft.json"
    draft = test_assistant.create_regression_draft(result, result["scenarios"][0]["scenario_id"],
                                                  "通过", "已核对", path)
    def replay():
        path.write_text(json.dumps(draft), encoding="utf8")
        return pilot_runner.main(["--draft", str(path), "--output-dir", str(tmp_path)])
    def metadata():
        return json.loads((tmp_path / "run_result.json").read_text(encoding="utf8"))["metadata"]["source_draft"]
    assert replay() == 0 and metadata()["human_verdict"] == "通过"
    draft["expected"]["business_expectation"] += "说明"
    assert replay() == 0 and metadata()["notice"] == "说明文案变更"
    draft["expected"]["expected_line"] += 1
    assert replay() == 0 and metadata()["evaluation"] == "new_evaluation"
    assert metadata()["human_verdict"] is None and metadata()["human_reason"] is None
    assert "新评测且不自动带入原人工结论" in (tmp_path / "review.html").read_text(encoding="utf8")
    draft["source_sha256"] = "0" * 64
    assert replay() == 2
    draft["scenario_id"] = "VARIANT-POS"
    draft["source_sha256"] = result["scenarios"][0]["source_sha256"]
    assert replay() == 2
    assert pilot_runner.main(["--mode", "https://example.invalid"]) == 2


def test_swap_source_under_same_path():
    samples = pilot_runner.load_pilot_samples(pilot_runner.DEFAULT_REPO_ROOT)
    provider, _ = pilot_runner.create_providers()
    for sample, count in zip(reversed(samples), [0, 1]):
        diff = pilot_runner.build_added_file_diff("anonymous.kt", sample["source_code"])
        assert len(provider.produce_candidate_findings(diff, context={"expected": not count})) == count


def test_provider_error_is_recorded(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("offline provider failed")
    monkeypatch.setattr(pilot_runner.OfflinePrimaryB2Stub, "produce_candidate_findings", fail)
    code, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, scenario="VARIANT-POS")
    assert code == 2
    call = result["scenarios"][0]["stages"]["b2_screening"]["calls"][0]
    assert "offline provider failed" in call["error"] and call["duration_ms"] >= 0


@pytest.mark.parametrize("gate", ["snippet_alignment", "cross_validation"])
def test_b25_cutoff_persists_evidence(tmp_path, monkeypatch, gate):
    original = pilot_runner.OfflinePrimaryB2Stub.produce_candidate_findings

    def produce(self, *args, **kwargs):
        findings = original(self, *args, **kwargs)
        finding, = findings
        if gate == "snippet_alignment":
            finding.evidence_refs[0].code_snippet = "missing_from_this_diff()"
        else:
            # The real CR-4 gate requires a view inflation or binding token.
            finding.rule_id = "CR-4"
        return findings

    monkeypatch.setattr(pilot_runner.OfflinePrimaryB2Stub, "produce_candidate_findings", produce)
    code, _ = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, scenario="VARIANT-POS")
    assert code == 1
    record, = json.loads((tmp_path / "run_result.json").read_text(encoding="utf8"))["scenarios"]
    assert (tmp_path / "review.html").stat().st_size > 0
    b2 = record["stages"]["b2_screening"]
    assert b2["insufficient_count"] == 1 and b2["verified_count"] == 0
    finding, = b2["insufficient_findings"]
    assert finding["review_status"] == "insufficient_evidence"
    assert finding["evidence_refs"] == b2["raw_findings"][0]["evidence_refs"]
    assert record["stages"]["b2a_adversarial"]["status_label"] == "B2.5 截断"
    assert test_assistant.diagnose_run_record(record)["first_divergence_stage"] == "B2_5_EVIDENCE_GATE"


def test_b4_error_preserves_completed_b2a(tmp_path, monkeypatch):
    from pipeline.stages.b4_gate import B4GateStage

    def fail(self, ctx, env, options):
        raise RuntimeError("B4 regression probe")

    monkeypatch.setattr(B4GateStage, "execute", fail)
    code, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, scenario="VARIANT-POS")
    record, = result["scenarios"]
    assert code == 2 and "B4 regression probe" in record["evidence_error"]
    diagnosis = test_assistant.diagnose_run_record(record)
    assert diagnosis["first_divergence_stage"] == "B4_GATE" and "证据不足" in diagnosis["suggested_action"]
    assert record["stage_events"]["B4_GATE"]["state"] == "error"
    assert record["stage_events"]["B2A_ADVERSARIAL"]["state"] == "completed"
    b2a = record["stages"]["b2a_adversarial"]
    assert b2a["triggered"] and b2a["call_count"] == 1 and b2a["proofs"]
    assert b2a["status_label"] == "已触发"


def test_diagnoses_target_despite_unrelated_confirmation(tmp_path):
    from copy import deepcopy
    _, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, fault="b2a_false_reject")
    pos, neg = result["scenarios"]
    b2a = pos["stages"]["b2a_adversarial"]
    unrelated = deepcopy(b2a["proofs"][0])
    unrelated["verdict"] = "CONFIRMED"
    unrelated["result_finding"]["evidence_refs"][0]["line"] += 1
    b2a["proofs"].append(unrelated)
    b2a["confirmed_count"] += 1
    assert test_assistant.diagnose_run_record(pos)["first_divergence_stage"] == "B2A_ADVERSARIAL"
    summary = test_assistant.diagnose_run_record(neg)["one_line_summary"]
    assert "0 候选" in summary and "6 项" in summary and "BLOCKED" in summary and "PASS" not in summary
    del neg["stage_events"]["B2_SCREENING"]
    assert test_assistant.diagnose_run_record(neg)["first_divergence_stage"] == "B2_SCREENING"


def test_page_preserves_record_and_escapes_untrusted_text(tmp_path):
    import re
    from review_builder import build_review_html
    _, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path)
    record = result["scenarios"][0]
    malicious = "</script><script>alert(1)</script>"
    record["expected"]["business_expectation"] = malicious
    record["assertions"][0]["status"] = "insufficient"
    record["assertions"][0]["detail"] = malicious
    record["evidence_error"] = malicious
    page = tmp_path / "review.html"
    build_review_html(result, page)
    markup = page.read_text(encoding="utf8")
    assert malicious not in markup
    embedded = re.search(r'<script type="application/json" id="run-result">(.*?)</script>', markup, re.S)
    assert json.loads(embedded[1]) == result
    assert "证据不足 / 运行异常" in markup and "&lt;script&gt;" in markup
    assert '<details class="raw-record"><summary>查看原始阶段记录' in markup
    assert "proof.final_grade=" in markup and "锁四后 result_finding 有效等级=" in markup
    assert "试点断言<br>" in markup and "B4 发布门禁<br>" in markup
    for item in record["stages"]["b4_gate"]["items"]:
        assert f"<td>{item['name']}</td><td>{item['status']}</td><td>{item['source']}</td>" in markup


def test_installed_edge_download_matches_cli_and_replays(tmp_path):
    import subprocess
    from jsonschema import validate
    source = tmp_path / "source"
    code, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, source, fault="b2a_false_reject")
    assert code == 1
    subprocess.run(["node", str(PILOT_DIR / "tests/edge_review.mjs"), str(tmp_path)], check=True, timeout=60)
    observation = json.loads((tmp_path / "edge-observation.json").read_text(encoding="utf8"))
    downloaded = Path(observation["download"])
    browser = json.loads(downloaded.read_text(encoding="utf8"))
    schema = json.loads((PILOT_DIR / "draft.schema.json").read_text(encoding="utf8"))
    sid = result["scenarios"][0]["scenario_id"]
    cli_path = tmp_path / "cli.json"
    assert test_assistant.main(["save-draft", "--input", str(source / "run_result.json"),
                                "--scenario", sid, "--verdict", "不通过", "--reason", "目标 CR-1 在 B2A 被错误推翻",
                                "--output", str(cli_path)]) == 0
    cli = json.loads(cli_path.read_text(encoding="utf8"))
    for draft in (browser, cli):
        validate(draft, schema)
    assert browser.keys() == cli.keys()
    assert all(browser[k] == cli[k] for k in cli if k not in ("created_at", "replay_command"))
    replay_dir = tmp_path / "replay"
    assert pilot_runner.main(["--draft", str(downloaded), "--output-dir", str(replay_dir)]) == 1
    replay = json.loads((replay_dir / "run_result.json").read_text(encoding="utf8"))
    assert replay["metadata"]["fault_mode"] == "b2a_false_reject"
    assert replay["scenarios"][0]["scenario_id"] == sid
    assert replay["scenarios"][0]["assertions"] == result["scenarios"][0]["assertions"]


def test_insufficient_assertion_and_assistant_cli(tmp_path, monkeypatch, capsys):
    def disabled(*args):
        pytest.fail("disabled assistant invoked")
    monkeypatch.setattr(pilot_runner, "diagnose_run_record", disabled)
    code, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, with_assistant=False)
    assert code == 0
    assert test_assistant.main(["pre-run"]) == 0
    assert test_assistant.main(["post-run", "--input", str(tmp_path / "run_result.json")]) == 0
    capsys.readouterr()
    record = result["scenarios"][0]
    record["assertions"][2]["status"] = "insufficient"
    diagnosis = test_assistant.diagnose_run_record(record)
    assert diagnosis["first_divergence_stage"] == "B2A_ADVERSARIAL"
    assert "证据不足" in diagnosis["suggested_action"]
    from review_builder import build_review_html
    page = build_review_html(result, tmp_path / "insufficient.html")
    assert "证据不足 / 运行异常" in page.read_text(encoding="utf8")


@pytest.mark.parametrize(("status", "style"), [
    ("PASS", "pill-pass"), ("ERROR", "pill-fail"), ("BLOCKED", "pill-fail"),
    ("SKIPPED", "pill-neutral"), ("UNKNOWN", "pill-neutral"),
])
def test_final_status_badge(tmp_path, status, style):
    from review_builder import build_review_html
    _, result = pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, scenario="VARIANT-POS")
    result["scenarios"][0]["stages"]["final_report"]["status"] = status
    page = build_review_html(result, tmp_path / "review.html").read_text(encoding="utf8")
    assert f'<span class="pill {style}">{status}</span>' in page
    if status != "PASS":
        assert f'<span class="pill pill-pass">{status}</span>' not in page


def test_expanded_assistant_wraps_long_paths(tmp_path):
    import re
    pilot_runner.run_pilot(pilot_runner.DEFAULT_REPO_ROOT, tmp_path, scenario="VARIANT-POS")
    page = (tmp_path / "review.html").read_text(encoding="utf8")
    rules = re.findall(r'([^{}]+)\{([^{}]*)\}', page.split("<style>")[1].split("</style>")[0])
    styles = "".join(body for selectors, body in rules if ".assistant-details" in
                     [selector.strip() for selector in selectors.split(",")])
    assert re.search(r"min-width:\s*0\b", styles)
    assert re.search(r"overflow-wrap:\s*anywhere\b", styles)
