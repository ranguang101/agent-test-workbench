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
    if "expected" in sample and sample["expected"] is None:
        return [f"核对变更范围与模型申报的已审文件：{repo_path}。",
                "逐项核对风险行、B2.5 证据门和独立反证；未知变更由人工判定。"]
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
            "中所有 transition 均为空与 `soloSharedTransition == null`，避免伪保护/仅打日志放行。"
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
    failed_assertions = [a for a in assertions if not a.get("passed", False) or a.get("status") == "insufficient"]
    expected = record.get("expected", {})
    if expected is None:
        failed = [a for a in assertions if not a.get("passed")]
        return {"first_divergence_stage": (next((k for k,v in record.get("stage_events",{}).items() if v.get("state")=="error"), "证据不足")
                                          if record.get("evidence_error") else (failed[0]["name"] if failed else "无偏离")),
                "one_line_summary": record.get("evidence_error") or ("流水线不变量失败" if failed else "无标签探索：流水线不变量通过，风险结论待人工核对"),
                "suggested_action": "请核对源码、候选与反证后填写人工裁决。","failed_assertion_ids":[a["id"] for a in failed]}
    should_hit = bool(expected.get("should_hit", False))

    b15 = stages.get("b1_5_triage", {})
    b2 = stages.get("b2_screening", {})
    b2a = stages.get("b2a_adversarial", {})
    b4 = stages.get("b4_gate", {})
    final = stages.get("final_report", {})

    events = record.get("stage_events", {})
    phases = {"B1_5_TRIAGE": "b1_5_triage", "B2_SCREENING": "b2_screening",
              "B2A_ADVERSARIAL": "b2a_adversarial", "B4_GATE": "b4_gate",
              "B5_REPORT": "final_report"}
    halted = any(e.get("termination") for e in events.values())
    missing = next((name for name, key in phases.items() if not stages.get(key) or (name not in events and not halted)), None)
    error_stage = next((name for name, event in events.items() if event.get("state") == "error"), None)
    insufficient = next((a for a in assertions if a.get("status") == "insufficient"), None)
    failed_ids = [a.get("id", "") for a in failed_assertions]
    advice = "请核对阶段证据后判定“不通过”。"

    target_confirmed = any(
        p.get("verdict") == "CONFIRMED" and p.get("rule_id") == expected.get("expected_rule_id")
        and any(r.get("file") == record.get("repo_path") and r.get("line") == expected.get("expected_line")
                for r in (p.get("result_finding") or {}).get("evidence_refs", []))
        for p in b2a.get("proofs", [])
    )
    if error_stage or record.get("evidence_error") or insufficient or missing:
        error = record.get("evidence_error") or (insufficient or {}).get("detail") or "核心阶段证据缺失"
        stage = error_stage or next((name for name in phases if name in str(error)), None)
        if not stage:
            aliases = (("B2A", "B2A_ADVERSARIAL"), ("B2.5", "B2_5_EVIDENCE_GATE"),
                       ("B2", "B2_SCREENING"), ("B4", "B4_GATE"), ("B5", "B5_REPORT"))
            stage = next((name for token, name in aliases if token in str(error)), None)
        if not stage:
            stage = next((name for name, key in phases.items()
                          if any("error" in c for c in stages.get(key, {}).get("calls", []))), None)
        assertion_stage = {"A1": "B1_5_TRIAGE", "A2": "B2_SCREENING", "A3": "B2A_ADVERSARIAL",
                           "A4": "B4_GATE"}
        stage = stage or missing or (insufficient or {}).get("stage") or assertion_stage.get(
            (insufficient or {}).get("id", "")[:2], "阶段待核实")
        summary = f"{stage} 证据不足。{error}"
        advice = "建议判定“证据不足”，补齐该阶段记录后复跑。"
    elif not failed_assertions and (not should_hit or target_confirmed):
        stage = "无偏离"
        path = ("B2 命中目标候选，B2A 确认并保留高危 Finding" if should_hit else
                "B2 正确过滤早退保护样本（0 候选），B2A 正常未触发")
        absent = sum(item.get("source") == "前提未提供" for item in b4.get("items", []))
        summary = f"试点断言全过。{path}。外部 {absent} 项前提未提供，发布门禁阻断（{final.get('status')}）。"
        if should_hit:
            summary += "高危结论依据目标 Finding 及其凭证，最终 BLOCKED 不单独证明高危阻断生效。"
        advice = "核对源码与阶段证据后可判定“通过”。"
    elif not b15.get("entered_b2"):
        stage, summary = "B1_5_TRIAGE", "分诊后未进入 B2 初筛。"
    elif any(i.startswith("B2_") for i in failed_ids):
        stage, summary = "B2_SCREENING", "B2 契约锁校验失败，请核对实际申报的审读路径与敏感特征安全解释。"
    elif should_hit and not b2.get("hit_target"):
        cutoff = b2a.get("status_label") == "B2.5 截断" or bool(b2.get("raw_target_candidates"))
        stage = "B2_5_EVIDENCE_GATE" if cutoff else "B2_SCREENING"
        summary = "候选在 B2.5 证据门截断。" if cutoff else "B2 未产生目标位置的原始候选。"
    elif any(i.startswith("A2") for i in failed_ids):
        stage, summary = "B2_SCREENING", "原始候选或物理锁与试点预期不符。"
    elif any(i.startswith("A3") for i in failed_ids) or (should_hit and not target_confirmed):
        stage, summary = "B2A_ADVERSARIAL", "目标候选的反证处置与试点断言不符，请核对其规则与证据行。"
    elif b4.get("is_passed") is not False:
        stage, summary = "B4_GATE", "发布门禁放行情况与离线前提不符。"
    else:
        stage, summary = "B5_REPORT", f"最终 Finding 或报告状态与预期不符（{final.get('status')}）。"

    return {"first_divergence_stage": stage, "one_line_summary": summary,
            "suggested_action": advice, "failed_assertion_ids": failed_ids}


def draft_diagnosis(record):
    diagnosis = (record.get("assistant") or {}).get("post_run_diagnosis")
    if diagnosis:
        return diagnosis
    return {"failed_assertion_ids": [a["id"] for a in record.get("assertions", []) if not a.get("passed")]}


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
    diagnosis = draft_diagnosis(target)
    from draft_contract import draft_template, validate_draft
    draft = {
        **draft_template(meta, target, diagnosis),
        "created_at": datetime.datetime.now().astimezone().isoformat(),
        "human_verdict": verdict,
        "human_reason": clean_reason,
        "replay_command": (
            f'& "{DEFAULT_REPO_ROOT / ".venv" / "Scripts" / "python.exe"}" '
            f'"{Path(__file__).resolve().parent / "pilot_runner.py"}" '
            + ("prepare --run-dir runs/draft-next " if target.get("expected") is None or meta.get("run_mode") == "antigravity_gemini_flash" else "")
            + f'--draft "{output_path}"'
        ),
    }
    validate_draft(draft)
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
