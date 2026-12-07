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
    assert pos["stages"]["b4_gate"]["is_passed"] is True
    assert pos["stages"]["final_report"]["status"] == "BLOCKED"
    assert all(a["passed"] for a in pos["assertions"])

    assert neg["stages"]["b1_5_triage"]["entered_b2"] is True
    assert neg["stages"]["b2_screening"]["raw_count"] == 0
    assert neg["stages"]["b2_screening"]["verified_count"] == 0
    assert neg["stages"]["b2_screening"]["lock1_passed"] is True
    assert neg["stages"]["b2a_adversarial"]["triggered"] is False
    assert neg["stages"]["b2a_adversarial"]["call_count"] == 0
    assert neg["stages"]["b2a_adversarial"]["status_label"] == "未触发"
    assert neg["stages"]["b4_gate"]["is_passed"] is True
    assert neg["stages"]["final_report"]["status"] == "PASS"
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
