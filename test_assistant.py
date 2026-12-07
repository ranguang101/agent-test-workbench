# -*- coding: utf-8 -*-
"""
按需轻量测试助手 (test_assistant.py)
定位：可选参谋工具，非 Runner 必经阻塞环节。
提供三项纯离线辅助能力：
1. 跑前边界提问 (pre-run)：基于代码结构与保护特征挑出易漏复核点；
2. 跑后异常定位 (post-run)：压缩轨迹定位“首次偏离阶段 + 一句话原因”；
3. 回归草稿导出 (save-draft)：将人工裁决（通过 / 不通过 / 证据不足）保存为可复跑草稿 JSON。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import sys
import uuid
from typing import Any, Dict, List, Optional

VALID_VERDICTS = ("通过", "不通过", "证据不足")

DEFAULT_REPO_ROOT = Path(os.environ.get("STABILITY_REPO_ROOT", r"D:\android-gerrit-stability-review"))
DEFAULT_MANIFEST_PATH = (
    DEFAULT_REPO_ROOT
    / "tests"
    / "fixtures"
    / "public_cases"
    / "androidx_transition"
    / "case_manifest.json"
)
TARGET_SAMPLE_IDS = (
    "OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS",
    "OSS-ANDROIDX-SHARED-TRANSITION-001-GUARDED-NEG",
)


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    """UTF-8 原子写入 JSON 文件"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def generate_pre_run_hints(sample: Dict[str, Any]) -> List[str]:
    """
    跑前边界提示（纯读代码与路径结构，不依赖样本预期标签）。
    """
    source_code = str(sample.get("source_code", ""))
    repo_path = str(sample.get("repo_path", ""))
    hints: List[str] = []

    if "soloSharedTransition = null" in source_code and "TransitionEffect(" in source_code:
        hints.append(
            "关注可空路径收敛：在 `mappedNames.isEmpty()` 分支将 `soloSharedTransition` 置空后，"
            "调用 `TransitionEffect(...)` 之前是否可能与全空集合一起触发空过渡崩溃。"
        )
    else:
        hints.append(
            "关注可空状态流向：核对目标函数内所有可空过渡对象到达构造/解引用点之前是否存在未覆盖分支。"
        )

    if "none {" in source_code and "return" in source_code:
        hints.append(
            "关注支配性早退守卫：检查 `return` 前的判空条件是否同时约束 `activeTransitionInfos` "
            "全部元素非空与 `soloSharedTransition == null`，避免伪保护/仅打日志放行。"
        )
    else:
        hints.append(
            "关注前置防御缺失：目标构造点之前未见显式早退 `return` 守卫，重点核对 B2 初筛是否精准定位到该行且 B2A 不误洗白。"
        )

    hints.append(
        f"关注流水线阶段衔接（{repo_path or '目标文件'}）：若 B2 正确过滤为 0 候选，"
        "确认锁一（inspected_files）是否同步满足且 B2A 保持未触发；若进入 B2A，核对四维反证理由是否与代码一致。"
    )
    return hints


def diagnose_run_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """
    跑后诊断：结合各阶段证据与硬断言，识别首次偏离阶段与一句话摘要。
    """
    stages = record.get("stages", {})
    assertions = record.get("assertions", [])
    failed_assertions = [a for a in assertions if not a.get("passed", False)]
    expected = record.get("expected", {})
    should_hit = bool(expected.get("should_hit", False))

    b15 = stages.get("b1_5_triage", {})
    b2 = stages.get("b2_screening", {})
    b2a = stages.get("b2a_adversarial", {})
    b4 = stages.get("b4_gate", {})
    final = stages.get("final_report", {})

    if not failed_assertions:
        if should_hit:
            return {
                "first_divergence_stage": "无偏离",
                "one_line_summary": (
                    "正例链路无偏离：B1.5 进入 B2，B2 命中目标 CR-1 并经 B2.5 校验，B2A 维持 CONFIRMED，最终状态为 BLOCKED。"
                ),
                "suggested_action": "可在确认证据与代码行匹配后裁决为“通过”。",
                "failed_assertion_ids": [],
            }
        return {
            "first_divergence_stage": "无偏离",
            "one_line_summary": (
                "负例链路无偏离：B1.5 进入 B2，B2 正确过滤带早退保护样本（0 候选），B2A 未触发，最终状态为 PASS。"
            ),
            "suggested_action": "可在复核早退保护条件与 B2A 未触发事实后裁决为“通过”。",
            "failed_assertion_ids": [],
        }

    if not b15.get("entered_b2", False):
        stage = "B1_5_TRIAGE"
        summary = f"B1.5 分诊阶段意外短路跳过（decision={b15.get('decision')}），未进入 B2 初筛。"
    elif should_hit and not b2.get("hit_target", False):
        stage = "B2_SCREENING"
        if b2.get("raw_count", 0) == 0:
            summary = "正例在 B2_SCREENING 初筛阶段漏报（raw_findings=0），后续 B2A 未触发，最终错误放行。"
        else:
            summary = (
                f"正例在 B2_SCREENING/B2.5 阶段失配（raw={b2.get('raw_count')}, "
                f"verified={b2.get('verified_count')}, insufficient={b2.get('insufficient_count')}），未能稳定传递目标 CR-1 至 B2A。"
            )
    elif (not should_hit) and b2.get("verified_count", 0) > 0:
        stage = "B2_SCREENING"
        summary = (
            f"负例在 B2_SCREENING 未能识别支配性早退保护，错误产出 {b2.get('verified_count')} 条候选并放行至 B2A。"
        )
    elif should_hit and (not b2a.get("triggered", False) or b2a.get("confirmed_count", 0) < 1):
        stage = "B2A_ADVERSARIAL"
        verdicts = [p.get("verdict") for p in b2a.get("proofs", [])]
        summary = (
            f"正例在 B2A_ADVERSARIAL 阶段发生误判（裁决={verdicts}，final_status={final.get('status')}），"
            "B2 已命中目标但 B2A 未维持 CONFIRMED 高危阻断。"
        )
    elif (not should_hit) and b2a.get("triggered", False) and len(final.get("findings", [])) > 0:
        stage = "B2A_ADVERSARIAL"
        summary = "负例误报候选进入 B2A_ADVERSARIAL 后未被推翻，最终报告仍残留误报 Finding。"
    elif not b4.get("is_passed", False):
        stage = "B4_GATE"
        summary = f"B4_GATE 关闸异常未通过（failed_items={b4.get('failed_items')}）。"
    else:
        stage = "B5_REPORT"
        summary = f"最终报告输出与预期不一致（status={final.get('status')}, findings={len(final.get('findings', []))}）。"

    return {
        "first_divergence_stage": stage,
        "one_line_summary": summary,
        "suggested_action": f"建议判定“不通过”并保存为回归草稿，聚焦核查 {stage}。",
        "failed_assertion_ids": [a.get("id") for a in failed_assertions],
    }


def create_regression_draft(
    run_result: Dict[str, Any],
    scenario_id: str,
    verdict: str,
    reason: str,
    output_path: Path,
) -> Dict[str, Any]:
    """
    将人工裁决沉淀为可复跑回归草稿 JSON。
    """
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"人工判定必须为 {VALID_VERDICTS} 之一，当前收到: {verdict!r}")
    clean_reason = reason.strip()
    if not clean_reason:
        raise ValueError("保存回归草稿必须附带一句非空理由")

    scenarios = run_result.get("scenarios", [])
    target = next((s for s in scenarios if s.get("scenario_id") == scenario_id), None)
    if target is None:
        available = [s.get("scenario_id") for s in scenarios]
        raise ValueError(f"未在运行结果中找到场景 {scenario_id!r}，可选场景: {available}")

    meta = run_result.get("metadata", {})
    diagnosis = diagnose_run_record(target)
    fault_mode = meta.get("fault_mode", "none")

    draft = {
        "schema_version": "hitl_regression_draft_v1",
        "draft_status": "draft_pending_promotion",
        "created_at": datetime.datetime.now().astimezone().isoformat(),
        "scenario_id": scenario_id,
        "sample_role": target.get("sample_role"),
        "repo_path": target.get("repo_path"),
        "source_sha256": target.get("source_sha256"),
        "fault_mode": fault_mode,
        "origin_repo_git_commit": meta.get("origin_repo_git_commit"),
        "source_run_timestamp": meta.get("timestamp"),
        "expected": target.get("expected"),
        "human_verdict": verdict,
        "human_reason": clean_reason,
        "first_divergence_stage": diagnosis.get("first_divergence_stage"),
        "failed_assertion_ids": diagnosis.get("failed_assertion_ids", []),
        "replay_command": (
            f'"{DEFAULT_REPO_ROOT / ".venv" / "Scripts" / "python.exe"}" '
            f'"{Path(__file__).resolve().parent / "pilot_runner.py"}" --draft "{output_path}"'
        ),
    }
    _write_json_atomic(output_path, draft)
    return draft


def _load_target_samples_readonly(manifest_path: Path) -> List[Dict[str, Any]]:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.parent
    samples: List[Dict[str, Any]] = []
    for item in data.get("samples", []):
        if item.get("sample_id") not in TARGET_SAMPLE_IDS:
            continue
        src_path = base_dir / item["source_file"]
        samples.append(
            {
                "scenario_id": item["sample_id"],
                "repo_path": item["repo_path"],
                "source_code": src_path.read_text(encoding="utf-8"),
            }
        )
    return samples


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="按需轻量测试助手（完全离线，非阻塞辅助）")
    sub = parser.add_subparsers(dest="command", required=True)

    pre_p = sub.add_parser("pre-run", help="生成跑前边界检查提醒")
    pre_p.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)

    post_p = sub.add_parser("post-run", help="诊断运行结果中的首次偏离阶段")
    post_p.add_argument("--input", type=Path, required=True, help="run_result.json 路径")

    draft_p = sub.add_parser("save-draft", help="将人工裁决保存为回归草稿 JSON")
    draft_p.add_argument("--input", type=Path, required=True, help="run_result.json 路径")
    draft_p.add_argument("--scenario", required=True, help="目标场景 ID")
    draft_p.add_argument("--verdict", required=True, choices=list(VALID_VERDICTS))
    draft_p.add_argument("--reason", required=True, help="一句简短判定理由")
    draft_p.add_argument("--output", type=Path, required=True, help="回归草稿输出路径")

    args = parser.parse_args(argv)

    if args.command == "pre-run":
        samples = _load_target_samples_readonly(args.manifest)
        result = {
            s["scenario_id"]: generate_pre_run_hints(s)
            for s in samples
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "post-run":
        run_data = json.loads(args.input.read_text(encoding="utf-8"))
        out = {
            s["scenario_id"]: diagnose_run_record(s)
            for s in run_data.get("scenarios", [])
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.command == "save-draft":
        run_data = json.loads(args.input.read_text(encoding="utf-8"))
        draft = create_regression_draft(
            run_result=run_data,
            scenario_id=args.scenario,
            verdict=args.verdict,
            reason=args.reason,
            output_path=args.output,
        )
        print(json.dumps(draft, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
