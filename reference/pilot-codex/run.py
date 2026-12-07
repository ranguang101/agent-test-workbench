"""Replay two public fixtures through the real pipeline with scripted providers."""

import argparse
import hashlib
import json
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from difflib import unified_diff
from enum import Enum
from pathlib import Path


HERE = Path(__file__).resolve().parent
DEFAULT_REPO = Path("D:/android-gerrit-stability-review")
FIXTURES = Path("tests/fixtures/public_cases/androidx_transition")
SAMPLE_SUFFIXES = ("VARIANT-POS", "GUARDED-NEG")


def plain(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    raise TypeError(f"不能序列化 {type(value).__name__}")


def dump(value):
    return json.dumps(value, default=plain, ensure_ascii=False, indent=2)


def samples(repo):
    directory = repo / FIXTURES
    manifest = json.loads((directory / "case_manifest.json").read_text(encoding="utf-8"))
    by_id = {item["sample_id"]: item for item in manifest["samples"]}
    for suffix in SAMPLE_SUFFIXES:
        sample = by_id[f'{manifest["case_id"]}-{suffix}']
        raw = (directory / sample["source_file"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != sample["raw_sha256"]:
            raise ValueError(f'公开夹具摘要不匹配：{sample["sample_id"]}')
        source = raw.decode("utf-8")
        path = sample["repo_path"]
        body = unified_diff([], source.splitlines(keepends=True), "/dev/null", f"b/{path}")
        diff = f"diff --git a/{path} b/{path}\nnew file mode 100644\n" + "".join(body)
        yield suffix, sample, source, diff


def offline_providers(suffix, sample, source, omit_positive):
    from adapters.llm_client import MockLLMProvider
    from core.models import (
        EvidenceGrade, EvidenceRef, EvidenceScope, ImpactLevel, ReviewStatus,
        RiskType, SeverityGrade, StabilityFinding,
    )

    result = []
    if suffix == "VARIANT-POS" and not omit_positive:
        # 固定响应的证据锚点取自源文本。评测预期由独立的样本清单读取。
        line, code = next(
            (number, text.strip())
            for number, text in enumerate(source.splitlines(), 1)
            if "val effect = TransitionEffect(" in text
        )
        result.append(StabilityFinding(
            change_id=sample["synthetic_change_id"],
            patchset=sample["synthetic_patchset"],
            rule_version="1.0.0",
            rule_id="CR-1",
            summary="全部过渡对象为空时仍构造 TransitionEffect",
            evidence="共享元素过渡可为空，且没有在所有普通过渡为空时提前返回。",
            evidence_refs=[EvidenceRef(
                id="EV-PUBLIC-01", file=sample["repo_path"], line=line, code_snippet=code,
            )],
            evidence_scope=EvidenceScope.SINGLE_FILE,
            risk_type=RiskType.CRASH,
            evidence_grade=EvidenceGrade.A,
            impact_level=ImpactLevel.HIGH,
            initial_grade=SeverityGrade.HIGH,
            review_status=ReviewStatus.NEEDS_REVIEW,
        ))
    mode = "HIGH_CRASH" if result else "CLEAN_PASS"
    # 两个角色用独立实例。替身只提供响应，全部阶段规则仍由原仓执行。
    return MockLLMProvider(mode, custom_findings=result), MockLLMProvider("NORMAL")


def capture_stage(stage, evidence):
    execute = stage.execute
    stage_name = stage.stage_id.value

    def observed(context, environment, options):
        outcome = execute(context, environment, options)
        data = {
            "B1_5_TRIAGE": context.triage,
            "B2_SCREENING": context.b2,
            "B2A_ADVERSARIAL": context.b2a,
            "B4_GATE": context.gate,
        }[stage_name]
        evidence[stage_name] = {
            "state": "executed" if data is not None else "no_result",
            "outcome": outcome.value,
            # Snapshot now because later stages may update Finding objects in place.
            "data": json.loads(dump(asdict(data))) if data is not None else None,
        }
        if stage_name == "B2A_ADVERSARIAL" and data is None:
            stage_record = evidence[stage_name]
            stage_record["state"] = "not_triggered"
            stage_record["reason"] = "B2 无通过验证的候选"
        return outcome

    stage.execute = observed


def assertions(sample, stages, report, error):
    expected = sample["expected"]

    def has_target(findings):
        return any(
            item["rule_id"] == (expected["expected_rule_id"] or "CR-1")
            and any(
                ref["file"] == sample["repo_path"]
                and (expected["expected_line"] is None or ref["line"] == expected["expected_line"])
                for ref in item["evidence_refs"]
            )
            for item in findings
        )

    b2 = stages["B2_SCREENING"]["data"]
    b2a = stages["B2A_ADVERSARIAL"]
    gate = stages["B4_GATE"]["data"]
    final = report.get("final_findings", [])
    should_hit = expected["should_hit"]
    conditions = [
        ("B2 到达且生成阶段结果", b2 is not None),
        ("B2 目标 Finding 符合样本预期", b2 is not None and
         has_target(b2["verified_findings"]) == should_hit),
        ("B2A 的处置或未触发符合路径", (
            b2a["state"] == "executed" and
            has_target(b2a["data"]["active_findings"])
        ) if should_hit else b2a["state"] == "not_triggered"),
        ("B4 有关闸结果且最终报告符合样本预期", gate is not None and bool(report)
         and has_target(final) == should_hit),
    ]
    return [
        {"label": label, "status": "insufficient" if error else ("pass" if ok else "fail")}
        for label, ok in conditions
    ]


def run_case(suffix, sample, source, diff, omit_positive):
    from adapters.diff_provider import SyntheticDiffProvider
    from pipeline.orchestrator import StabilityPipelineOrchestrator

    change = sample["synthetic_change_id"]
    patchset = sample["synthetic_patchset"]
    primary, adversary = offline_providers(suffix, sample, source, omit_positive)
    pipeline = StabilityPipelineOrchestrator(
        SyntheticDiffProvider({f"{change}_{patchset}": diff}),
        primary, adversary,
    )
    stages = {
        name: {"state": "not_reached", "data": None}
        for name in ("B1_5_TRIAGE", "B2_SCREENING", "B2A_ADVERSARIAL", "B4_GATE")
    }
    for stage in pipeline.stages:
        if stage.stage_id.value in stages:
            capture_stage(stage, stages)
    report = {}
    error = None
    try:
        report = json.loads(dump(asdict(pipeline.run(change, patchset))))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    return {
        "name": suffix,
        "sample_id": sample["sample_id"],
        "input_sha256": sample["raw_sha256"],
        "repo_path": sample["repo_path"],
        "source": source,
        "diff": diff,
        "expected": sample["expected"],
        "models": {"B2": primary.get_model_identity(), "B2A": adversary.get_model_identity()},
        "stages": stages,
        "report": report,
        "error": error,
        "checks": assertions(sample, stages, report, error),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    parser.add_argument("--fault", choices=("none", "omit-positive"),
                        help="刻意让正例初筛返回空列表，验证假绿会被发现。")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--plan", action="store_true", help="仅查看离线试点关注点。")
    selection.add_argument("--draft", type=Path, help="复跑人工复核页下载的场景草稿。")
    args = parser.parse_args()
    repo = args.repo.resolve(strict=True)
    if HERE.is_relative_to(repo) or repo.is_relative_to(HERE):
        parser.error("原仓与产物目录须分开。")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(repo))
    commit = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
    ).strip()
    cases = list(samples(repo))
    fault = args.fault or "none"
    if args.plan:
        print("正例：核对双空时的构造路径，以及 CR-1 在 B2、B2A 与最终报告中的去向。")
        print("负例：核对提前返回的保护条件；B2 没有候选时，B2A 应显示未触发。")
        print("检查器：使用 --fault omit-positive，确认漏报能被捕获。")
        return 0
    if args.draft:
        try:
            draft = json.loads(args.draft.read_text(encoding="utf-8"))
            run = draft["source_run"]
            cases = [
                item for item in cases if item[1]["sample_id"] == draft["scenario"]
                and item[1]["raw_sha256"] == draft["fixture_sha256"]
                and item[1]["expected"] == draft["expected"]
            ]
            if len(cases) != 1 or draft["status"] != "draft" or run["mode"] != "offline-scripted":
                raise ValueError("草稿与当前公开样本或运行模式不匹配")
            if run["fault"] not in ("none", "omit-positive"):
                raise ValueError("草稿中的故障模式不受支持")
            if run["git_commit"] != commit:
                print("提示：原仓 Git 版本已改变，本次将记录当前版本。", file=sys.stderr)
            fault = args.fault or run["fault"]
        except (KeyError, TypeError, ValueError, OSError) as exc:
            parser.error(f"无法复跑草稿：{exc}")
    now = datetime.now(timezone.utc)
    data = {
        "timestamp": now.isoformat(),
        "git_commit": commit,
        "mode": "offline-scripted",
        "fault": fault,
        "cases": [run_case(*sample, omit_positive=fault == "omit-positive") for sample in cases],
    }
    out = HERE / "runs" / f"{now:%Y%m%dT%H%M%S.%fZ}-{fault}"
    out.mkdir(parents=True)
    payload = dump(data)
    (out / "evidence.json").write_text(payload + "\n", encoding="utf-8")
    template = (HERE / "review.html").read_text(encoding="utf-8")
    # Avoid treating public source/diff content as HTML or ending the script tag.
    embedded = payload.replace("<", "\\u003c").replace("&", "\\u0026")
    (out / "review.html").write_text(template.replace("__PILOT_DATA__", embedded), encoding="utf-8")
    print(f"Review: {out / 'review.html'}")
    for case in data["cases"]:
        print(case["name"], [check["status"] for check in case["checks"]])
    return 2 if any(case["error"] for case in data["cases"]) else int(
        any(check["status"] != "pass" for case in data["cases"] for check in case["checks"])
    )


if __name__ == "__main__":
    raise SystemExit(main())
