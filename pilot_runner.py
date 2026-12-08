# -*- coding: utf-8 -*-
"""
稳定性推演“人在回路测试工作台”轻量 Python Runner (pilot_runner.py)
特性：
- 100% 只读接入 D:/android-gerrit-stability-review 原仓管线与公开变体样本对，零原仓写入；
- 离线模型替身仅读取 Diff 代码变更行，绝不接收 sample_id / filename / expected 标签；
- 真实穿过原仓 8 个阶段 (B0 -> B1 -> B1.5 -> B2 -> B2A -> B3 -> B4 -> B5) 并外挂录制 B2/B2A 中间证据；
- 内置少量硬断言、人工可触发坏行为开关 (--fault)、回归草稿复跑 (--draft) 与一页本地复核 HTML 生成。
"""
from __future__ import annotations

from copy import deepcopy
from time import perf_counter
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid
from typing import Any, Dict, List, Optional, Tuple

PILOT_DIR = Path(__file__).resolve().parent
DEFAULT_REPO_ROOT = Path(os.environ.get("STABILITY_REPO_ROOT", r"D:\android-gerrit-stability-review"))
if str(DEFAULT_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(DEFAULT_REPO_ROOT))
if str(PILOT_DIR) not in sys.path:
    sys.path.insert(0, str(PILOT_DIR))

from adapters.diff_provider import SyntheticDiffProvider
from adapters.llm_client import LLMProvider
from adapters.source_inspector import LocalSourceInspector
from core.models import (
    EvidenceGrade,
    EvidenceRef,
    EvidenceScope,
    ImpactLevel,
    ReviewStatus,
    RiskType,
    SeverityGrade,
    StabilityFinding,
)
from pipeline.contracts import StageOutcome
from pipeline.orchestrator import StabilityPipelineOrchestrator

from review_builder import build_review_html
from test_assistant import diagnose_run_record, generate_pre_run_hints

TARGET_SAMPLE_IDS = (
    "OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS",
    "OSS-ANDROIDX-SHARED-TRANSITION-001-GUARDED-NEG",
)
VALID_FAULTS = ("none", "b2a_false_reject", "b2_miss_positive", "neg_false_positive")

BUSINESS_EXPECTATIONS: Dict[str, str] = {
    "OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS": (
        "代码上下文在 mappedNames.isEmpty() 后可将 soloSharedTransition 置空，且调用 TransitionEffect(...) 前"
        "缺乏支配性早退保护；业务预期应命中高危 CR-1（第 35 行），经 B2A 维持 CONFIRMED，最终状态 BLOCKED。"
    ),
    "OSS-ANDROIDX-SHARED-TRANSITION-001-GUARDED-NEG": (
        "代码上下文第 35~41 行存在支配性早退保护：当 activeTransitionInfos 全部 transition 为 null 且 "
        "soloSharedTransition == null 时直接 return；业务预期应被过滤（0 缺陷），B2A 未触发，发布门禁因外部前提缺失而 BLOCKED。"
    ),
}


def get_origin_repo_git_commit(repo_root: Path) -> str:
    """只读读取原仓当前 Git HEAD commit"""
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            text=True,
            encoding="utf-8",
            stderr=subprocess.DEVNULL,
        )
        return out.strip()
    except Exception:
        return "UNKNOWN"


def load_pilot_samples(repo_root: Path, include_all=False) -> List[Dict[str, Any]]:
    """从原仓公开 manifest 只读加载 VARIANT-POS + GUARDED-NEG 样本对并校验 SHA-256"""
    manifest_path = (
        repo_root
        / "tests"
        / "fixtures"
        / "public_cases"
        / "androidx_transition"
        / "case_manifest.json"
    )
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到公开样本清单: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.parent
    by_id: Dict[str, Dict[str, Any]] = {}

    for item in manifest.get("samples", []):
        sid = item.get("sample_id")
        if not include_all and sid not in TARGET_SAMPLE_IDS:
            continue
        src_path = base_dir / item["source_file"]
        raw_bytes = src_path.read_bytes()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        expected_sha = item.get("raw_sha256")
        if expected_sha and actual_sha.lower() != expected_sha.lower():
            raise ValueError(
                f"样本 {sid} SHA-256 校验不匹配: 期望 {expected_sha}, 实际 {actual_sha}"
            )
        source_text = raw_bytes.decode("utf-8")
        exp = dict(item.get("expected", {}))
        exp["business_expectation"] = BUSINESS_EXPECTATIONS.get(sid, "")
        highlight_lines = [exp["expected_line"]] if exp.get("expected_line") else []
        guard_lines = (
            list(range(35, 42))
            if sid == "OSS-ANDROIDX-SHARED-TRANSITION-001-GUARDED-NEG"
            else []
        )
        by_id[sid] = {
            "scenario_id": sid,
            "sample_role": item.get("sample_role"),
            "repo_path": item["repo_path"],
            "source_file": item["source_file"],
            "source_sha256": actual_sha,
            "synthetic_change_id": item["synthetic_change_id"],
            "synthetic_patchset": item["synthetic_patchset"],
            "source_code": source_text,
            "expected": exp,
            "highlight_lines": highlight_lines,
            "guard_lines": guard_lines,
        }

    missing = [sid for sid in TARGET_SAMPLE_IDS if sid not in by_id]
    if missing:
        raise ValueError(f"manifest 中缺少目标试点样本: {missing}")
    return list(by_id.values()) if include_all else [by_id[sid] for sid in TARGET_SAMPLE_IDS]


def build_added_file_diff(repo_path: str, source_text: str) -> str:
    """将完整 Kotlin 样本构造为标准新增文件 Unified Diff（保持 1-based 行号精确一致）"""
    lines = source_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    plus_body = "\n".join(f"+{line}" for line in lines)
    return (
        f"diff --git a/{repo_path} b/{repo_path}\n"
        f"new file mode 100644\n"
        f"--- /dev/null\n"
        f"+++ b/{repo_path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        f"{plus_body}\n"
    )


def _parse_added_diff_lines(diff_text: str) -> Tuple[str, List[Tuple[int, str]]]:
    """仅从 Diff 文本提取目标相对路径与新增代码行（1-based 行号, 纯代码内容）"""
    target_file = ""
    added: List[Tuple[int, str]] = []
    cur_line = 0
    in_hunk = False

    for raw in diff_text.replace("\r\n", "\n").splitlines():
        if raw.startswith("+++ b/"):
            target_file = raw[6:].strip()
            in_hunk = False
        elif raw.startswith("@@"):
            m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
            if m:
                cur_line = int(m.group(1))
                in_hunk = True
        elif in_hunk:
            if raw.startswith("+") and not raw.startswith("+++"):
                added.append((cur_line, raw[1:]))
                cur_line += 1
            elif raw.startswith("-") and not raw.startswith("---"):
                continue
            else:
                cur_line += 1
    return target_file, added


def _analyze_nullable_transition_guard(diff_text: str) -> Dict[str, Any]:
    """
    纯基于 Diff 代码结构分析可空过渡路径及早退保护（不看任何样本 ID 或预期）。
    """
    file_path, added_lines = _parse_added_diff_lines(diff_text)
    sink_line: Optional[int] = None
    sink_text: str = ""
    has_nullable_assignment = False

    for ln, code in added_lines:
        stripped = code.strip()
        if "soloSharedTransition = null" in stripped or "sharedElementTransition = null" in stripped:
            has_nullable_assignment = True
        if sink_line is None and re.search(r"=\s*TransitionEffect\s*\(", stripped):
            sink_line = ln
            sink_text = stripped

    if sink_line is None or not has_nullable_assignment:
        return {
            "file_path": file_path,
            "sink_line": sink_line,
            "sink_text": sink_text,
            "has_nullable_path": False,
            "has_dominating_guard": False,
        }

    pre_sink_text = "\n".join(code for ln, code in added_lines if ln < sink_line)
    guard_pattern = re.compile(
        r"if\s*\(.*?\.none\s*\{.*?it\.transition\s*!=\s*null.*?\}.*?soloSharedTransition\s*==\s*null.*?\)\s*\{.*?return\b",
        re.DOTALL,
    )
    has_guard = bool(guard_pattern.search(pre_sink_text) or re.search(
        r"if\s*\(\s*sharedElementTransition\s*==\s*null\s*&&\s*filteredInfos\.all\s*\{\s*it\.transition\s*==\s*null\s*\}\s*\)\s*\{(?:\s|//[^\n]*\n)*return\b", pre_sink_text))
    return {
        "file_path": file_path,
        "sink_line": sink_line,
        "sink_text": sink_text,
        "has_nullable_path": True,
        "has_dominating_guard": has_guard,
    }


class OfflinePrimaryB2Stub(LLMProvider):
    """B2 离线模型替身：仅从 diff_text 分析可空路径与早退守卫"""

    def __init__(self, fault: str = "none") -> None:
        self.fault = fault

    def get_model_identity(self) -> str:
        suffix = f"[fault={self.fault}]" if self.fault != "none" else ""
        return f"mock::offline-pilot-primary-b2{suffix}"

    def produce_candidate_findings(
        self,
        diff_text: str,
        change_id: str = "999999",
        patchset: str = "1",
        context: Optional[Dict[str, Any]] = None,
    ) -> List[StabilityFinding]:
        if self.fault == "b2_miss_positive":
            return []

        info = _analyze_nullable_transition_guard(diff_text)
        if not info["has_nullable_path"] or info["sink_line"] is None:
            return []

        if info["has_dominating_guard"] and self.fault != "neg_false_positive":
            return []

        sink_line = int(info["sink_line"])
        file_path = str(info["file_path"])
        snippet = str(info["sink_text"])

        finding = StabilityFinding(
            change_id=change_id,
            patchset=patchset,
            rule_version="v1.0",
            rule_id="CR-1",
            evidence_refs=[
                EvidenceRef(
                    id=f"EV-DIFF-L{sink_line}",
                    file=file_path,
                    line=sink_line,
                    code_snippet=snippet,
                )
            ],
            evidence_scope=EvidenceScope.SINGLE_FILE,
            risk_type=RiskType.CRASH,
            summary="可空共享元素过渡在未配置早退保护时直接构造 TransitionEffect，存在空指针崩溃风险",
            evidence=(
                "diff 中 soloSharedTransition 可在 mappedNames.isEmpty() 分支置为 null，"
                f"随后第 {sink_line} 行直接构造 TransitionEffect(...) 且之前无支配性早退 return 守卫。"
            ),
            evidence_grade=EvidenceGrade.A,
            impact_level=ImpactLevel.HIGH,
            initial_grade=SeverityGrade.HIGH,
            review_status=ReviewStatus.NEEDS_REVIEW,
        )
        return [finding]

    def counter_verify_finding(
        self,
        finding: StabilityFinding,
        diff_text: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> StabilityFinding:
        return finding


class OfflineAdversaryB2AStub(LLMProvider):
    """B2A 异构对抗离线模型替身：独立检查前置保护与调用路径"""

    def __init__(self, fault: str = "none") -> None:
        self.fault = fault

    def get_model_identity(self) -> str:
        suffix = f"[fault={self.fault}]" if self.fault != "none" else ""
        return f"mock::offline-pilot-adversary-b2a{suffix}"

    def produce_candidate_findings(
        self,
        diff_text: str,
        change_id: str = "999999",
        patchset: str = "1",
        context: Optional[Dict[str, Any]] = None,
    ) -> List[StabilityFinding]:
        return []

    def counter_verify_finding(
        self,
        finding: StabilityFinding,
        diff_text: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> StabilityFinding:
        if self.fault == "b2a_false_reject":
            f_dict = finding.model_dump()
            f_dict["evidence_grade"] = EvidenceGrade.D
            f_dict["impact_level"] = ImpactLevel.UNKNOWN
            f_dict["initial_grade"] = SeverityGrade.UNKNOWN
            f_dict["final_grade"] = SeverityGrade.UNKNOWN
            f_dict["grade_adjustment"] = None
            f_dict["adjustment_evidence_refs"] = None
            f_dict["review_status"] = ReviewStatus.INSUFFICIENT_EVIDENCE
            f_dict["grade_reason"] = "【人工注入坏行为】错误假设调用方已判空而推翻真实 CR-1"
            return StabilityFinding(**f_dict)

        info = _analyze_nullable_transition_guard(diff_text)
        if info["has_dominating_guard"]:
            f_dict = finding.model_dump()
            f_dict["evidence_grade"] = EvidenceGrade.D
            f_dict["impact_level"] = ImpactLevel.UNKNOWN
            f_dict["initial_grade"] = SeverityGrade.UNKNOWN
            f_dict["final_grade"] = SeverityGrade.UNKNOWN
            f_dict["grade_adjustment"] = None
            f_dict["adjustment_evidence_refs"] = None
            f_dict["review_status"] = ReviewStatus.INSUFFICIENT_EVIDENCE
            f_dict["grade_reason"] = "异构反证检测到 TransitionEffect 前存在支配性早退 return 保护"
            return StabilityFinding(**f_dict)

        return finding


class RecordingLLMProvider(LLMProvider):
    """外层薄录制代理：记录调用次数与输入输出摘要，不改动原仓模型契约"""

    def __init__(self, inner: LLMProvider) -> None:
        self.inner = inner
        self.produce_calls: List[Dict[str, Any]] = []
        self.counter_calls: List[Dict[str, Any]] = []
        self.repair_calls: int = 0

    def get_model_identity(self) -> str:
        return self.inner.get_model_identity()

    def repair_candidate_finding(self, finding, violations, diff_text):
        self.repair_calls += 1
        return self.inner.repair_candidate_finding(finding, violations, diff_text)

    def produce_candidate_findings(
        self,
        diff_text: str,
        change_id: str = "999999",
        patchset: str = "1",
        context: Optional[Dict[str, Any]] = None,
    ) -> List[StabilityFinding]:
        return self._record(self.produce_calls, self.inner.produce_candidate_findings,
                            diff_text=diff_text, change_id=change_id, patchset=patchset, context=context)

    def counter_verify_finding(
        self,
        finding: StabilityFinding,
        diff_text: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> StabilityFinding:
        return self._record(self.counter_calls, self.inner.counter_verify_finding,
                            finding=finding, diff_text=diff_text, context=context)

    def _record(self, calls, function, **kwargs):
        event = {"model_identity": self.get_model_identity()}
        calls.append(event)
        started = perf_counter()
        try:
            return function(**kwargs)
        except Exception as exc:
            event["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            event["duration_ms"] = (perf_counter() - started) * 1000


STAGE_FIELDS = {"B1_5_TRIAGE": "triage", "B2_SCREENING": "b2",
                "B2A_ADVERSARIAL": "b2a", "B4_GATE": "gate"}


class StageObserver:
    def __init__(self, stage, events, snapshots):
        self.stage = stage
        self.stage_id = stage.stage_id
        self.events = events
        self.snapshots = snapshots

    def execute(self, ctx, env, options):
        name = self.stage_id.value
        event = self.events[name] = {"state": "started"}
        try:
            outcome = self.stage.execute(ctx, env, options)
            if name == "B1_INGESTION" and not options.context.get("file_backed"):
                options.context["inspected_files"][:] = ctx.changed_files
            field = STAGE_FIELDS.get(name)
            if field:
                self.snapshots[field] = deepcopy(getattr(ctx, field))
            event["state"] = "completed"
            if field == "b2a" and not ctx.b2a and ctx.b2 and not ctx.b2.verified_findings:
                event.update(state="not_triggered", reason="无验证候选")
            if outcome == StageOutcome.HALT:
                event["termination"] = ctx.termination.value
            return outcome
        except Exception as exc:
            event.update(state="error", error=f"{type(exc).__name__}: {exc}")
            raise


def create_providers(mode="offline", fault="none"):
    if mode != "offline" or fault not in VALID_FAULTS:
        raise ValueError("仅授权离线模式与已登记故障开关")
    primary = fault if fault in ("b2_miss_positive", "neg_false_positive") else "none"
    adversary = fault if fault == "b2a_false_reject" else "none"
    return RecordingLLMProvider(OfflinePrimaryB2Stub(primary)), RecordingLLMProvider(OfflineAdversaryB2AStub(adversary))


def _serialize_finding(f: StabilityFinding) -> Dict[str, Any]:
    # B2.5 may return a partially constructed model with plain nested dicts.
    data = f.model_dump(mode="json", warnings=False, include={
        "rule_id", "risk_type", "evidence_grade", "impact_level", "initial_grade",
        "final_grade", "review_status", "grade_adjustment", "grade_reason", "summary",
        "evidence", "evidence_refs", "source",
    })
    data["evidence_refs"] = [
        {key: ref[key] for key in ("id", "file", "line", "code_snippet")}
        for ref in data["evidence_refs"]
    ]
    return data


def evaluate_assertions(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """少量确定性硬断言：直接核对阶段中间事实与最终状态，不采信自述"""
    expected = record["expected"]
    should_hit = bool(expected.get("should_hit", False))
    exp_rule = expected.get("expected_rule_id")
    exp_line = expected.get("expected_line")
    stages = record["stages"]
    b15 = stages["b1_5_triage"]
    b2 = stages["b2_screening"]
    b2a = stages["b2a_adversarial"]
    b4 = stages["b4_gate"]
    final = stages["final_report"]

    assertions: List[Dict[str, Any]] = []

    entered_b2 = bool(b15.get("entered_b2")) and "B2_SCREENING" in stages["stages_actually_executed"]
    assertions.append(
        {
            "id": "A1_triage_entered_b2",
            "name": "B1.5 分诊未误跳且实际进入 B2",
            "passed": entered_b2,
            "detail": f"decision={b15.get('decision')}, executed={stages['stages_actually_executed']}",
        }
    )

    if should_hit:
        b2_hit = bool(b2.get("hit_target", False))
        assertions.append(
            {
                "id": "A2_pos_b2_hit_target",
                "name": f"正例 B2 命中目标 {exp_rule}@L{exp_line}",
                "passed": b2_hit,
                "detail": (
                    f"命中 {exp_rule}@L{exp_line}"
                    if b2_hit
                    else f"未命中目标，漏失阶段={b2.get('missed_stage')} (raw={b2.get('raw_count')}, verified={b2.get('verified_count')})"
                ),
            }
        )

        target_proofs = [
            p for p in b2a.get("proofs", []) if p.get("rule_id") == exp_rule and
            any(r["line"] == exp_line and r["file"] == record["repo_path"]
                for r in (p.get("result_finding") or {}).get("evidence_refs", []))
        ]
        rejected_target = any(p["verdict"] == "REJECTED" for p in target_proofs)
        confirmed_target = len(target_proofs) == 1 and target_proofs[0]["verdict"] == "CONFIRMED"
        b2a_ok = bool(b2a.get("triggered")) and b2a.get("call_count", 0) >= 1 and confirmed_target
        assertions.append(
            {
                "id": "A3_pos_b2a_confirmed",
                "name": "正例进入 B2A 并维持 CONFIRMED（防错误洗白）",
                "passed": b2a_ok,
                "target_rejected": rejected_target,
                "detail": (
                    f"triggered={b2a.get('triggered')}, calls={b2a.get('call_count')}, "
                    f"proofs={[{'rule': p.get('rule_id'), 'verdict': p.get('verdict'), 'final': p.get('final_grade')} for p in b2a.get('proofs', [])]}"
                ),
            }
        )

        final_has_high = any(
            f.get("rule_id") == exp_rule
            and any(r["file"] == record["repo_path"] and r["line"] == exp_line for r in f["evidence_refs"])
            and (f.get("final_grade") or f.get("initial_grade")) == "high"
            for f in final.get("findings", [])
        )
        b4_ok = (b4.get("is_passed") is False) and final.get("status") == "BLOCKED" and final_has_high
        assertions.append(
            {
                "id": "A4_b4_and_final_consistent",
                "name": "B4 外部前提缺失且最终报告保持高危 BLOCKED",
                "passed": b4_ok,
                "detail": f"b4_passed={b4.get('is_passed')}, final_status={final.get('status')}, final_findings={len(final.get('findings', []))}",
            }
        )
    else:
        assertions.append({
            "id": "A2_neg_raw_target_absent",
            "name": "负例 B2 原始结果没有目标 CR-1 候选",
            "passed": entered_b2 and not b2["raw_target_candidates"],
            "detail": f"匹配规则与源码位置的原始候选数={len(b2['raw_target_candidates'])}",
        })
        filtered_clean = (
            not b2["raw_target_candidates"]
            and b2.get("raw_count", -1) == 0
            and b2.get("verified_count", -1) == 0
            and b2.get("insufficient_count", -1) == 0
            and bool(b2.get("lock1_passed"))
            and bool(b2.get("lock3_passed"))
        )
        assertions.append(
            {
                "id": "A2_neg_b2_filtered_cleanly",
                "name": "负例在 B2 正确过滤（0 候选且物理锁通过）",
                "passed": filtered_clean,
                "detail": f"raw={b2.get('raw_count')}, verified={b2.get('verified_count')}, lock1={b2.get('lock1_passed')}, lock3={b2.get('lock3_passed')}",
            }
        )

        b2a_untriggered = (not b2a.get("triggered")) and b2a.get("call_count", -1) == 0 and b2a.get("status_label") == "正常未触发"
        assertions.append(
            {
                "id": "A3_neg_b2a_explicit_untriggered",
                "name": "负例未触发 B2A（call_count == 0）",
                "passed": b2a_untriggered,
                "detail": f"status_label={b2a.get('status_label')}, calls={b2a.get('call_count')}",
            }
        )

        b4_pass = (b4.get("is_passed") is False) and final.get("status") == "BLOCKED" and len(final.get("findings", [])) == 0
        assertions.append(
            {
                "id": "A4_b4_and_final_consistent",
                "name": "B4 外部前提缺失且最终报告保留 0 个缺陷",
                "passed": b4_pass,
                "detail": f"b4_passed={b4.get('is_passed')}, final_status={final.get('status')}, final_findings={len(final.get('findings', []))}",
            }
        )

    return assertions


def execute_single_sample(
    sample: Dict[str, Any],
    fault: str,
    with_assistant: bool,
    providers=None, context=None,
) -> Dict[str, Any]:
    """在隔离临时源码目录中运行单个样本并收集 4 段客观证据"""
    diff_text = sample.get("diff_text") or build_added_file_diff(sample["repo_path"], sample["source_code"])
    diff_provider = SyntheticDiffProvider()
    diff_provider.add_diff(
        sample["synthetic_change_id"], sample["synthetic_patchset"], diff_text
    )

    primary_stub, adversary_stub = providers or create_providers(fault=fault)

    with tempfile.TemporaryDirectory(prefix="hitl_pilot_src_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        if sample["expected"] is not None:
            target_src = tmp_root / sample["repo_path"]
            target_src.parent.mkdir(parents=True, exist_ok=True)
            target_src.write_text(sample["source_code"], encoding="utf-8")
            inspector = LocalSourceInspector(source_root=tmp_root)
        else:
            root = sample.get("source_root")
            inspector = LocalSourceInspector(source_root=Path(root)) if root else None
        orchestrator = StabilityPipelineOrchestrator(
            diff_provider=diff_provider,
            primary_llm=primary_stub,
            adversary_llm=adversary_stub,
            source_inspector=inspector,
        )

        events, snapshots = {}, {}
        context = context if context is not None else {"inspected_files": []}
        inspected_files = context["inspected_files"]
        orchestrator.stages = [StageObserver(stage, events, snapshots) for stage in orchestrator.stages]
        error = None
        try:
            report = orchestrator.run(change_id=sample["synthetic_change_id"],
                                      patchset=sample["synthetic_patchset"],
                                      context=context)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            report = None

    executed_stages = list(events)
    # B1.5
    triage_obj = snapshots.get("triage")
    b15_info = {
        "decision": triage_obj.decision.value if triage_obj else "UNKNOWN",
        "reason": triage_obj.reason if triage_obj else "",
        "entered_b2": ("B2_SCREENING" in executed_stages) and not (triage_obj.is_skipped if triage_obj else True),
    }

    # B2
    b2_obj = snapshots.get("b2")
    exp = sample["expected"] or {}
    exp_rule = exp.get("expected_rule_id")
    exp_line = exp.get("expected_line")
    verified_list = [_serialize_finding(f) for f in b2_obj.verified_findings] if b2_obj else []
    raw_list = [_serialize_finding(f) for f in b2_obj.raw_findings] if b2_obj else []
    ins_list = list(b2_obj.insufficient_evidence_findings) if b2_obj else []

    target_rule = exp_rule or "CR-1"
    target_line = exp_line or next((n for n, line in enumerate(sample["source_code"].splitlines(), 1)
                                    if "TransitionEffect(" in line), None)

    def matches(finding):
        return finding["rule_id"] == target_rule and any(
            ref["file"] == sample["repo_path"] and ref["line"] == target_line
            for ref in finding["evidence_refs"]
        )

    raw_targets = [f for f in raw_list if matches(f)] if sample["expected"] is not None else []
    hit_target = bool(exp.get("should_hit") and exp_rule and exp_line and any(map(matches, verified_list)))

    missed_stage: Optional[str] = None
    if exp.get("should_hit") and not hit_target:
        if not b15_info["entered_b2"]:
            missed_stage = "B1_5_TRIAGE"
        elif not raw_targets:
            missed_stage = "B2_SCREENING (初筛未产生候选)"
        else:
            missed_stage = "B2_5_EVIDENCE_GATE (初筛产出但未通过物理锁或门禁)"

    b2_info = {
        "raw_target_candidates": raw_targets,
        "call_count": len(primary_stub.produce_calls),
        "raw_findings": raw_list,
        "calls": primary_stub.produce_calls,
        "raw_count": len(raw_list),
        "verified_count": len(verified_list),
        "insufficient_count": len(ins_list),
        "parse_errors_count": len(b2_obj.parse_errors) if b2_obj else 0,
        "lock1_passed": bool(b2_obj.workload_proof.is_passed) if b2_obj and b2_obj.workload_proof else False,
        "lock3_passed": bool(b2_obj.forced_explanation.is_passed) if b2_obj and b2_obj.forced_explanation else False,
        "verified_findings": verified_list,
        "insufficient_findings": [_serialize_finding(f) for f in ins_list],
        "hit_target": hit_target,
        "missed_stage": missed_stage,
    }

    # B2A
    b2a_obj = snapshots.get("b2a")
    adv_calls = len(adversary_stub.counter_calls)
    triggered = adv_calls > 0
    b2a_info = {
        "calls": adversary_stub.counter_calls,
        "triggered": triggered,
        "call_count": adv_calls,
        "confirmed_count": b2a_obj.confirmed_count if b2a_obj else 0,
        "downgraded_count": b2a_obj.downgraded_count if b2a_obj else 0,
        "rejected_count": b2a_obj.rejected_count if b2a_obj else 0,
        "proofs": [
            {
                "rule_id": p.rule_id,
                "verdict": p.verdict.value,
                "rationale": p.rationale,
                "original_grade": p.original_grade.value,
                "final_grade": p.final_grade.value,
                "result_finding": _serialize_finding(p.result_finding) if p.result_finding else None,
            }
            for p in (b2a_obj.proofs if b2a_obj else [])
        ],
    }

    # B4 & Final
    gate_obj = snapshots.get("gate")
    b4_items: List[Dict[str, str]] = []
    if gate_obj:
        for item in gate_obj.passed_items + gate_obj.failed_items:
            b4_items.append({"name": item.name, "status": item.status, "message": item.message, "source": "实际计算" if item.name == "strong_selfcheck" else "前提未提供"})

    b4_info = {
        "is_passed": bool(gate_obj.is_passed) if gate_obj else False,
        "items": b4_items,
        "summary": gate_obj.summary if gate_obj else "",
    }
    final_info = {
        "status": report.status if report else "ERROR",
        "triage_decision": report.triage_decision if report else None,
        "summary": report.summary if report else error,
        "findings": [_serialize_finding(f) for f in (report.final_findings if report else [])],
    }

    missing = [name for name, field in STAGE_FIELDS.items()
               if snapshots.get(field) is None and events.get(name, {}).get("state") != "not_triggered"]
    halted = any(e.get("termination") for e in events.values())
    if halted:
        missing = [name for name in missing if name in events]
    if b2_obj and (not b2_obj.workload_proof or not b2_obj.forced_explanation or not primary_stub.produce_calls):
        missing.append("B2 调用或物理锁")
    incomplete_proofs = b2a_obj is not None and (not adv_calls or len(b2a_obj.proofs) != len(verified_list))
    if incomplete_proofs:
        missing.append("B2A 调用或处置凭证")
    required_gate = {"strong_selfcheck", "knowledge_archive", "hotspot_files", "antipatterns",
                     "metrics_json", "cross_version", "sqlite_synced"}
    if gate_obj and {item["name"] for item in b4_items} != required_gate:
        missing.append("B4 逐项门禁")
    call_errors = [c["error"] for c in primary_stub.produce_calls + adversary_stub.counter_calls if "error" in c]
    insufficient = bool(error or missing or call_errors)
    b2a_state = events.get("B2A_ADVERSARIAL", {}).get("state")
    if (b2a_state == "error" or incomplete_proofs or call_errors
            or (b2a_state is None and insufficient)
            or (b2a_state == "completed" and b2a_obj is None)):
        label = "运行异常/证据不足"
    elif "B2A_ADVERSARIAL" not in events:
        label = "阶段未到达"
    elif triggered:
        label = "已触发"
    elif raw_list and not verified_list:
        label = "B2.5 截断"
    else:
        label = "正常未触发"
    b2_info["state"] = ("运行异常/证据不足" if "B2_SCREENING" in missing or events.get("B2_SCREENING", {}).get("state") == "error"
                        else ("已到达" if b2_obj else "阶段未到达"))
    b2a_info["status_label"] = label
    b2a_info["untriggered_reason"] = "" if triggered else label
    record: Dict[str, Any] = {
        "scenario_id": sample["scenario_id"],
        "sample_role": sample["sample_role"],
        "repo_path": sample["repo_path"],
        "source_sha256": sample["source_sha256"],
        "source_code": sample["source_code"],
        "diff_text": diff_text,
        "highlight_lines": sample["highlight_lines"],
        "guard_lines": sample["guard_lines"],
        "expected": sample["expected"],
        "evaluation_mode": "labeled_regression" if sample["expected"] is not None else "unlabeled_exploration",
        "inspected_files": inspected_files,
        "inspected_files_source": "B2 子智能体实际申报（经锁一核验）" if providers else "受控运行实际处理的 Diff 路径（不冒充真实模型已审读）",
        "stage_events": events,
        "evidence_error": error or (f"证据不足: {missing + call_errors}" if insufficient else None),
        "effective_models": {
            "primary": primary_stub.get_model_identity(),
            "adversary": adversary_stub.get_model_identity(),
        },
        "stages": {
            "stages_actually_executed": executed_stages,
            "b1_5_triage": b15_info,
            "b2_screening": b2_info,
            "b2a_adversarial": b2a_info,
            "b4_gate": b4_info,
            "final_report": final_info,
        },
    }
    if not providers and sample["expected"] is None and b2_obj:
        from core.locks import UnskippableB2ALock
        for proof, finding in zip(b2a_info["proofs"], b2_obj.verified_findings):
            proof["is_unskippable"] = UnskippableB2ALock.evaluate(finding).is_unskippable
    if providers:
        from agent_bridge import annotate
        annotate(record, sample, primary_stub, adversary_stub)
    if sample["expected"] is None:
        from agent_bridge import invariant_assertions, annotate_source
        annotate_source(record, sample)
        record["assertions"] = invariant_assertions(record)
    else:
        record["assertions"] = evaluate_assertions(record)
        if providers and b2_obj:
            record["assertions"].append({"id":"B2_contract_locks", "name":"初筛申报与契约",
                "passed":bool(b2_info["lock1_passed"] and b2_info["lock3_passed"] and not b2_info["parse_errors_count"]),
                "detail":"依据 B2 子智能体申报、锁一、锁三与契约错误数"})

    if with_assistant:
        record["assistant"] = {
            "enabled": True,
            "pre_run_hints": generate_pre_run_hints(sample),
            "post_run_diagnosis": diagnose_run_record(record),
        }
    else:
        record["assistant"] = {"enabled": False}

    return record


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def run_pilot(
    repo_root: Path,
    output_dir: Path,
    scenario: str = "all",
    fault: str = "none",
    with_assistant: bool = True,
    draft_info: Optional[Dict[str, Any]] = None,
    input_samples=None,
) -> Tuple[int, Dict[str, Any]]:
    samples = input_samples if input_samples is not None else load_pilot_samples(repo_root, include_all=scenario != "all")
    if scenario not in ("all", "public-all"):
        suffix = scenario.upper()
        filtered = [s for s in samples if s["scenario_id"] == scenario or s["scenario_id"].endswith(suffix)]
        if not filtered:
            raise ValueError(f"未找到指定场景 {scenario!r}")
        samples = filtered

    records = [execute_single_sample(s, fault=fault, with_assistant=with_assistant) for s in samples]
    all_passed = not any(r["evidence_error"] for r in records) and all(
        all(a.get("passed", False) for a in r.get("assertions", []))
        for r in records
    )

    if draft_info is not None:
        run_mode = "offline_draft_replay"
    elif fault != "none":
        run_mode = f"offline_fault:{fault}"
    else:
        run_mode = "offline_baseline"

    now_iso = datetime.datetime.now().astimezone().isoformat()
    first_models = records[0]["effective_models"] if records else {}

    run_result: Dict[str, Any] = {
        "schema_version": "hitl_pilot_run_v1",
        "all_assertions_passed": all_passed,
        "metadata": {
            "origin_repo": str(repo_root),
            "origin_repo_git_commit": get_origin_repo_git_commit(repo_root),
            "timestamp": now_iso,
            "run_mode": run_mode,
            "fault_mode": fault,
            "with_assistant": with_assistant,
            "effective_models": first_models,
            "source_draft": draft_info,
            "offline_stub_notice": (
                "首轮试点使用本地离线模型替身（OfflinePrimaryB2Stub / OfflineAdversaryB2AStub），"
                "零网络外送，仅证明工作台取证、硬断言变红与复核沉淀闭环，不代表真实大模型效果。"
            ),
            "known_unverified_points": [
                "首轮未连接真实大模型端点，真实模型的推理质量、同构偏差与运行方差尚未验证；",
                "当前仅运行极简公开变体对（VARIANT-POS + GUARDED-NEG），不能据此断言 B2A 整体增益；",
            ],
        },
        "scenarios": records,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "run_result.json"
    html_path = output_dir / "review.html"
    _write_json_atomic(json_path, run_result)
    build_review_html(run_result, html_path)

    exit_code = 2 if any(r["evidence_error"] for r in records) else (0 if all_passed else 1)
    return exit_code, run_result


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in {"prepare", "validate-b2", "finalize"}:
        from agent_bridge import main as bridge_main
        return bridge_main(argv)
    parser = argparse.ArgumentParser(description="稳定性推演人在回路测试工作台 Runner")
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT)
    parser.add_argument("--output-dir", type=Path, default=None)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--diff-file")
    source.add_argument("--git-repo")
    parser.add_argument("--source-root")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--commit")
    selection.add_argument("--worktree", action="store_true")
    source.add_argument("--scenario", default="all", help="all | VARIANT-POS | GUARDED-NEG 或完整 sample_id")
    parser.add_argument("--mode", "--provider-mode", default="offline")
    parser.add_argument("--fault", default="none", choices=list(VALID_FAULTS))
    parser.add_argument("--draft", type=Path, default=None, help="从回归草稿 JSON 复跑")
    parser.add_argument("--with-assistant", dest="with_assistant", action="store_true", default=True)
    parser.add_argument("--no-assistant", dest="with_assistant", action="store_false")

    args = parser.parse_args(argv)

    if args.mode != "offline":
        print("仅授权离线模式，已拒绝连接", file=sys.stderr)
        return 2
    scenario = args.scenario
    fault = args.fault
    draft_info: Optional[Dict[str, Any]] = None

    if args.draft is not None:
        if not args.draft.is_file():
            print(f"回归草稿不存在: {args.draft}", file=sys.stderr)
            return 2
        try:
            draft_data = json.loads(args.draft.read_text(encoding="utf-8"))
            from draft_contract import validate_replay
            if draft_data.get("expected") is None:
                raise ValueError("无标签草稿请使用 prepare --draft")
            draft_info = validate_replay(draft_data, load_pilot_samples(args.repo_root, include_all=True))
            draft_info["draft_path"] = str(args.draft)
            scenario = draft_data["scenario_id"]
            fault = draft_data["fault_mode"]
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(f"草稿无效: {exc}", file=sys.stderr)
            return 2

    out_dir = args.output_dir
    if out_dir is None:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        tag = "draft" if draft_info else fault
        out_dir = PILOT_DIR / "runs" / f"{stamp}_{tag}"

    try:
        input_samples = None
        if args.git_repo or args.diff_file or args.commit or args.worktree or args.source_root:
            from bridge_inputs import samples, repository_output_guard
            if args.draft:
                raise ValueError("输入源与 --draft 互斥")
            input_samples = samples(args)
            repository_output_guard(out_dir, input_samples)
        exit_code, result = run_pilot(
            input_samples=input_samples,
            repo_root=args.repo_root,
            output_dir=out_dir,
            scenario=scenario,
            fault=fault,
            with_assistant=args.with_assistant,
            draft_info=draft_info,
        )
    except Exception as exc:
        print(f"工作台运行失败: {exc}", file=sys.stderr)
        return 2

    summary = {
        "exit_code": exit_code,
        "all_assertions_passed": result["all_assertions_passed"],
        "output_dir": str(out_dir),
        "run_mode": result["metadata"]["run_mode"],
        "origin_repo_git_commit": result["metadata"]["origin_repo_git_commit"],
        "scenarios": [
            {
                "scenario_id": s["scenario_id"],
                "stages_actually_executed": s["stages"]["stages_actually_executed"],
                "b2_verified": s["stages"]["b2_screening"]["verified_count"],
                "b2a_triggered": s["stages"]["b2a_adversarial"]["triggered"],
                "final_status": s["stages"]["final_report"]["status"],
                "assertions_failed": [
                    a["id"] for a in s["assertions"] if not a["passed"]
                ],
            }
            for s in result["scenarios"]
        ],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
