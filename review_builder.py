# -*- coding: utf-8 -*-
"""
一页本地复核视图生成器 (review_builder.py)
生成单个完全自包含、零外部网络依赖的 UTF-8 HTML 复核页面 (review.html)。
核心设计原则：
- 一屏并排展示源码代码上下文、4 段流水线证据（B1.5 / B2 / B2A / B4+最终报告）、硬断言与元数据；
- 测试助手建议默认放入折叠 <details>，避免先入为主锚定人工判断；
- 人工裁决仅保留“通过 / 不通过 / 证据不足”+ 一句话理由，支持一键保存回归草稿 JSON。
"""
from __future__ import annotations

import html
import json
from pathlib import Path
import sys
from typing import Any, Dict, List


def _safe_json_for_script(obj: Any) -> str:
    """安全嵌入 <script> 的 JSON 字符串（防止 </script> 闭合破坏）"""
    return json.dumps(obj, ensure_ascii=False).replace("<", r"\u003c")


def _text(value):
    return html.escape(str(value))


def _json_text(value):
    return _text(json.dumps(value, ensure_ascii=False, indent=2))


def _duration(stage):
    return sum(call.get("duration_ms", 0) for call in stage.get("calls", []))


def _incomplete(record):
    return bool(record.get("evidence_error") or any(
        assertion.get("status") == "insufficient" for assertion in record.get("assertions", [])))


def _render_source_lines(
    source_code: str,
    highlight_lines: List[int],
    guard_lines: List[int],
) -> str:
    """渲染带行号和高亮的代码块"""
    hl_set = set(highlight_lines)
    guard_set = set(guard_lines)
    rows: List[str] = []
    for idx, line in enumerate(source_code.splitlines(), start=1):
        cls = "code-line"
        badge = ""
        if idx in hl_set:
            cls += " line-target"
            badge = '<span class="line-tag tag-target">目标风险行</span>'
        elif idx in guard_set:
            cls += " line-guard"
            if idx == min(guard_set):
                badge = '<span class="line-tag tag-guard">保护守卫块</span>'
        rows.append(
            f'<div class="{cls}"><span class="ln">{idx:>3}</span>'
            f'<span class="lc">{html.escape(line) or " "}</span>{badge}</div>'
        )
    return "\n".join(rows)


def _render_scenario_section(scenario: Dict[str, Any], idx: int) -> str:
    sid = html.escape(str(scenario.get("scenario_id", "")))
    role = html.escape(str(scenario.get("sample_role", "")))
    repo_path = html.escape(str(scenario.get("repo_path", "")))
    sha = html.escape(str(scenario.get("source_sha256", "")))
    expected = scenario.get("expected") or {}
    stages = scenario.get("stages", {})
    assertions = scenario.get("assertions", [])
    assistant = scenario.get("assistant")

    expectation = expected.get("business_expectation", "") if scenario.get("expected") is not None else "无预设金标（实战项目探索评估 · 待人工裁决）"
    b15 = stages.get("b1_5_triage", {})
    b2 = stages.get("b2_screening", {})
    b2a = stages.get("b2a_adversarial", {})
    b4 = stages.get("b4_gate", {})
    final = stages.get("final_report", {})
    executed_stages = stages.get("stages_actually_executed", [])

    all_pass = all(a.get("passed", False) for a in assertions)
    overall_badge = (
        '<span class="pill pill-pass">全部硬断言通过</span>'
        if all_pass
        else '<span class="pill pill-fail">存在硬断言失败（红灯）</span>'
    )

    incomplete = _incomplete(scenario)
    if incomplete:
        overall_badge = '<span class="pill pill-warn">证据不足 / 运行异常</span>'
    events = scenario.get("stage_events", {})
    code_html = _render_source_lines(
        str(scenario.get("source_code", "")),
        list(scenario.get("highlight_lines", [])),
        list(scenario.get("guard_lines", [])),
    )

    source_panels = ""
    if scenario.get("display_kind") == "Unified Diff" and scenario.get("sources"):
        references = [ref for f in b2.get("raw_findings", []) + final.get("findings", [])
                      for ref in f.get("evidence_refs", [])]
        for path, content in scenario["sources"].items():
            lines = [ref["line"] for ref in references if ref["file"] == path]
            source_panels += (f"<details><summary>工作区源码 · {_text(path)}</summary>"
                              f'<div class="code-box">{_render_source_lines(content, lines, [])}</div></details>')
    # 1. B1.5
    b15_entered = bool(b15.get("entered_b2", False))
    b15_html = (
        f'<div class="stage-box">'
        f'<div class="stage-title">1. B1.5 确定性分诊 '
        f'<span class="pill {"pill-pass" if b15_entered else "pill-fail"}">'
        f'{"已进入 B2" if b15_entered else "已跳过/未进 B2"}</span></div>'
        f'<div>状态：{_text(events.get("B1_5_TRIAGE", {}).get("state", "未到达"))} · 决策：<code>{html.escape(str(b15.get("decision", "")))}</code></div>'
        f'<div class="muted">{html.escape(str(b15.get("reason", "")))}</div>'
        f'</div>'
    )

    # 2. B2
    b2_findings = b2.get("verified_findings", []) or []
    b2_insufficient = b2.get("insufficient_findings", []) or []
    b2_missed_stage = b2.get("missed_stage")
    b2_findings_desc = (
        "<br/>".join(
            f"• <code>{html.escape(str(f.get('rule_id')))}</code> "
            f"[{html.escape(str(f.get('initial_grade')))}] "
            f"@L{html.escape(str((f.get('evidence_refs') or [{}])[0].get('line', '?')))} — "
            f"{html.escape(str(f.get('summary', '')))}"
            for f in b2_findings
        )
        or '<span class="muted">无保留候选（0 条）</span>'
    )
    b2_miss_html = (
        f'<div class="warn-line">漏失阶段标定：<code>{html.escape(str(b2_missed_stage))}</code></div>'
        if b2_missed_stage
        else ""
    )
    b2_html = (
        f'<div class="stage-box">'
        f'<div class="stage-title">2. B2 初筛与 B2.5 物理锁 '
        f'<span class="pill {"pill-pass" if b2.get("hit_target") or (not expected.get("should_hit") and b2.get("verified_count", 0) == 0) else "pill-warn"}">'
        f'raw={_text(b2.get("raw_count", 0))} / verified={_text(b2.get("verified_count", 0))}</span></div>'
        f'<div>模型调用次数：<code>{_text(b2.get("call_count", 0))}</code> | '
        f'锁一(工作量)：<code>{"PASS" if b2.get("lock1_passed") else "FAIL"}</code> | '
        f'锁三(敏感特征)：<code>{"PASS" if b2.get("lock3_passed") else "FAIL"}</code> | '
        f'insufficient：<code>{len(b2_insufficient)}</code></div>'
        f'<div class="detail-block">{b2_findings_desc}</div>'
        f'<div>{_text(b2.get("state"))} · 调用耗时 {_duration(b2):.2f} ms</div>'
        f'<details><summary>原始目标候选与截断详情</summary><pre>{_json_text({"raw_target_candidates": b2.get("raw_target_candidates", []), "insufficient_findings": b2_insufficient})}</pre></details>'
        f'{b2_miss_html}'
        f'</div>'
    )

    # 3. B2A
    b2a_triggered = bool(b2a.get("triggered", False))
    b2a_status_label = str(b2a.get("status_label", "未触发" if not b2a_triggered else "已触发"))
    proofs = b2a.get("proofs", []) or []
    if b2a_triggered and proofs:
        proof_rows = "<br/>".join(
            f"• <code>{html.escape(str(p.get('rule_id')))}</code> "
            f"裁决=<b>{html.escape(str(p.get('verdict')))}</b> "
            f"反证返回等级 proof.final_grade=<b>{_text(p.get('final_grade'))}</b> · "
            f"锁四后 result_finding 有效等级=<b>{_text((p.get('result_finding') or {}).get('final_grade') or (p.get('result_finding') or {}).get('initial_grade') or '无')}</b> · "
            f"{html.escape(str(p.get('rationale', '')))}"
            + (f"<pre>{_json_text(p['counter_dimensions'])}</pre>" if "counter_dimensions" in p else "")
            for p in proofs
        )
    elif b2a_triggered:
        proof_rows = '<span class="muted">已调用但未产生证明条目</span>'
    else:
        proof_rows = (
            f'<span class="muted">{html.escape(str(b2a.get("untriggered_reason", "B2 无候选进入，B2A 未触发")))}</span>'
        )
    b2a_html = (
        f'<div class="stage-box">'
        f'<div class="stage-title">3. B2A 异构对抗处置 '
        f'<span class="pill {"pill-info" if b2a_triggered else "pill-neutral"}">{html.escape(b2a_status_label)}</span></div>'
        f'<div>对抗模型调用次数：<code>{_text(b2a.get("call_count", 0))}</code> | '
        f'耗时 {_duration(b2a):.2f} ms · 确认={_text(b2a.get("confirmed_count", 0))}, 降级={_text(b2a.get("downgraded_count", 0))}, 推翻={_text(b2a.get("rejected_count", 0))}</div>'
        f'<div class="detail-block">{proof_rows}</div>'
        f'</div>'
    )

    # 4. B4 & Final
    final_findings = final.get("findings", []) or []
    final_findings_desc = (
        "<br/>".join(
            f"• <code>{html.escape(str(f.get('rule_id')))}</code> "
            f"final=<b>{html.escape(str(f.get('final_grade') or f.get('initial_grade')))}</b> "
            f"status=<code>{html.escape(str(f.get('review_status')))}</code> — "
            f"{html.escape(str(f.get('grade_reason') or f.get('summary', '')))}"
            for f in final_findings
        )
        or '<span class="muted">最终报告无缺陷条目（0 条）</span>'
    )
    b4_items = b4.get("items", []) or []
    gate_rows = "".join(
        f"<tr><td>{_text(i.get('name'))}</td><td>{_text(i.get('status'))}</td><td>{_text(i.get('source'))}</td></tr>"
        for i in b4_items
    )
    gate_status = ("证据不足" if not b4_items else ("通过" if b4.get("is_passed") else "BLOCKED"))
    final_status = str(final.get("status", ""))
    status_class = {"PASS": "pill-pass", "BLOCKED": "pill-fail", "ERROR": "pill-fail"}.get(
        final_status, "pill-neutral"
    )
    b4_html = (
        f'<div class="stage-box">'
        f'<div class="stage-title">4. B4 关闸与最终报告 '
        f'<span class="pill {status_class}">{html.escape(final_status)}</span></div>'
        f'<div class="outcomes"><div>试点断言<br>{overall_badge}</div><div>B4 发布门禁<br><b>{gate_status}</b></div></div>'
        f'<table><thead><tr><th>发布项</th><th>状态</th><th>来源</th></tr></thead><tbody>{gate_rows}</tbody></table>'
        f'<p>因外部门禁本已阻断，最终 BLOCKED 不单独作为高危阻断生效证明。</p>'
        f'<div class="detail-block">{final_findings_desc}</div>'
        f'<div class="muted">实际执行阶段：<code>{" → ".join(html.escape(str(s)) for s in executed_stages)}</code></div>'
        f'<div class="muted">报告摘要：{html.escape(str(final.get("summary", "")))}</div>'
        f'</div>'
    )

    # Assertions
    assertion_rows = []
    for a in assertions:
        passed = bool(a.get("passed", False))
        insufficient_row = a.get("status") == "insufficient" or (incomplete and not passed)
        assertion_rows.append(
            f'<div class="assert-row {"assert-pass" if passed else "assert-fail"}">'
            f'<span class="pill {"pill-warn" if insufficient_row else ("pill-pass" if passed else "pill-fail")}">{"证据不足" if insufficient_row else ("PASS" if passed else "FAIL")}</span>'
            f'<b>{html.escape(str(a.get("id")))}</b>：{html.escape(str(a.get("name")))}'
            f'<div class="muted">{html.escape(str(a.get("detail", "")))}</div>'
            f'</div>'
        )
    assertions_html = "\n".join(assertion_rows)

    # Assistant (folded by default - no 'open' attribute!)
    if assistant and assistant.get("enabled", False):
        hints_li = "".join(
            f"<li>{html.escape(str(h))}</li>" for h in assistant.get("pre_run_hints", [])
        )
        diag = assistant.get("post_run_diagnosis", {})
        assistant_inner = (
            f'<div><b>跑后首次偏离阶段</b>：<code>{html.escape(str(diag.get("first_divergence_stage", "")))}</code></div>'
            f'<div><b>一句话诊断</b>：{html.escape(str(diag.get("one_line_summary", "")))}</div>'
            f'<div><b>建议动作</b>：{html.escape(str(diag.get("suggested_action", "")))}</div>'
            f'<div style="margin-top:8px;"><b>跑前边界检查提醒</b>：<ul>{hints_li}</ul></div>'
        )
    else:
        assistant_inner = (
            '<div class="muted">本次运行未启用按需测试助手（<code>--no-assistant</code>），'
            '证明工作台主流程不依赖助手即可独立取证与复核。</div>'
        )

    return f"""
    <section class="scenario-card" id="scenario-{idx}" data-scenario-id="{sid}">
      <div class="card-header">
        <div>
          <h2>场景 {idx + 1}：{sid}</h2>
          <div class="meta-line">角色：<code>{role}</code> | 路径：<code>{repo_path}</code> | SHA-256：<code>{sha[:16]}...</code></div>
        </div>
        <div>{overall_badge}</div>
      </div>

      <div class="grid-two">
        <div class="panel">
          <h3>上下文源码与事先预期</h3>
          <div class="expect-box">
            <div><b>事先业务预期</b>：{_text(expectation)}</div>
            <div class="muted">预期命中：<code>{_text(expected.get("should_hit"))}</code> | 预期规则：<code>{html.escape(str(expected.get("expected_rule_id")))}</code> | 预期行号：<code>{html.escape(str(expected.get("expected_line")))}</code></div>
          </div>
          <p>{_text(scenario.get("inspected_files_source", ""))}<br><code>{_text(", ".join(scenario.get("inspected_files", [])))}</code></p>
          <div>{_text(scenario.get("display_kind", ""))}</div>
          <div class="code-box">{code_html}</div>{source_panels}
        </div>

        <div class="panel">
          <h3>四段流水线客观证据</h3>
          {b15_html}
          {b2_html}
          {b2a_html}
          {b4_html}
        </div>
      </div>

      <div class="panel" style="margin-top:12px;">
        <h3>硬断言校验结果</h3>
        {assertions_html}
      </div>

      <p class="warn-line">{_text(scenario.get("evidence_error") or "")}</p>
      <details class="raw-record"><summary>查看原始阶段记录</summary><pre>{_json_text({"stage_events": events, "stages": stages})}</pre></details>
      <details class="assistant-details">
        <summary>按需测试助手诊断（默认折叠防锚定，点击展开）</summary>
        <div class="assistant-body">{assistant_inner}</div>
      </details>

      <div class="panel human-panel">
        <h3>人工裁决与回归草稿沉淀</h3>
        <div class="verdict-row">
          <label><input type="radio" name="verdict-{idx}" value="通过" /> 通过</label>
          <label><input type="radio" name="verdict-{idx}" value="不通过" /> 不通过</label>
          <label><input type="radio" name="verdict-{idx}" value="证据不足" /> 证据不足</label>
        </div>
        <div class="reason-row">
          <input type="text" id="reason-{idx}" aria-label="判定理由" required placeholder="请填写一句简短判定理由（例如：B2A 错误洗白正例 CR-1 导致高危未阻断）" />
          <button type="button" onclick="saveDraft({idx})">保存为回归草稿 (JSON)</button>
        </div>
        <div id="draft-status-{idx}" class="draft-status" role="status"></div>
        <pre id="draft-preview-{idx}" class="draft-preview" style="display:none;"></pre>
      </div>
    </section>
    """


def build_review_html(run_result: Dict[str, Any], output_path: Path) -> Path:
    """将运行结果渲染为单页自包含本地复核 HTML"""
    meta = run_result.get("metadata", {})
    scenarios = run_result.get("scenarios", [])
    models = meta.get("effective_models", {})
    all_passed = bool(run_result.get("all_assertions_passed", False))

    scenarios_html = "\n".join(
        _render_scenario_section(s, idx) for idx, s in enumerate(scenarios)
    )
    unverified_li = "".join(
        f"<li>{html.escape(str(item))}</li>"
        for item in meta.get("known_unverified_points", [])
    )

    from draft_contract import draft_template
    from test_assistant import draft_diagnosis
    client_payload = {
        "metadata": meta,
        "scenarios": [
            {"draft": draft_template(meta, s, draft_diagnosis(s)), "scenario_id": s["scenario_id"]}
            for s in scenarios
        ],
    }

    run_incomplete = any(_incomplete(s) for s in scenarios)
    call_summary = []
    for title, key in (("B2", "b2_screening"), ("B2A", "b2a_adversarial")):
        observations = [s["stages"].get(key, {}) for s in scenarios]
        call_summary.append(f"{title} {sum(o.get('call_count', 0) for o in observations)} 次 / "
                            f"{sum(_duration(o) for o in observations):.2f} ms")
    draft = meta.get("source_draft") or {}
    replay_html = ""
    if draft:
        notice = draft.get("notice", "")
        if draft.get("evaluation") == "new_evaluation":
            notice += "：新评测且不自动带入原人工结论"
        replay_html = f"<div><b>草稿复跑</b><p>{_text(draft.get('evaluation'))} · {_text(notice)}</p><code>{_text(draft.get('draft_path'))}</code></div>"

    step_run = meta.get("run_mode") == "antigravity_gemini_flash"
    replay_prefix = f'& "{sys.executable}" "{Path(__file__).with_name("pilot_runner.py").resolve()}" --draft '
    if step_run or any(s.get("expected") is None for s in scenarios):
        replay_prefix = replay_prefix.replace(" --draft ", " prepare --run-dir runs/draft-next --draft ")
    page_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>稳定性推演工作台 · 一页本地复核视图</title>
  <style>
    :root {{
      --bg: #f6f8fa; --card: #ffffff; --border: #d0d7de; --text: #1f2328; --muted: #59636e;
      --pass-bg: #dafbe1; --pass-fg: #116329; --fail-bg: #ffebe9; --fail-fg: #cf222e;
      --warn-bg: #fff8c5; --warn-fg: #9a6700; --info-bg: #ddf4ff; --info-fg: #0969da;
      --neutral-bg: #eaeef2; --neutral-fg: #57606a;
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; padding: 20px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.5; }}
    code {{ background: #eff1f3; padding: 1px 5px; border-radius: 4px; font-family: Consolas, Monaco, monospace; font-size: 12.5px; }}
    .container {{ max-width: 1440px; margin: 0 auto; }}
    .banner {{ background: #fff8c5; border: 1px solid #d4a72c; border-radius: 8px; padding: 12px 16px; margin-bottom: 16px; }}
    .meta-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 10px; background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px; margin-bottom: 18px; }}
    .scenario-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 18px; margin-bottom: 22px; }}
    .card-header {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 1px solid var(--border); padding-bottom: 10px; margin-bottom: 14px; gap: 12px; }}
    .card-header h2 {{ margin: 0 0 4px 0; font-size: 17px; }}
    .meta-line, .muted {{ color: var(--muted); font-size: 12.5px; }}
    .grid-two {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
    @media (max-width: 1024px) {{ .grid-two {{ grid-template-columns: 1fr; }} }}
    .panel {{ border: 1px solid var(--border); border-radius: 8px; padding: 12px; background: #fbfcfd; }}
    .panel h3 {{ margin: 0 0 10px 0; font-size: 14.5px; border-bottom: 1px solid #eaeef2; padding-bottom: 6px; }}
    .expect-box {{ background: #f0f6fc; border: 1px solid #b6e3ff; border-radius: 6px; padding: 8px 10px; margin-bottom: 10px; font-size: 13px; }}
    .code-box {{ background: #ffffff; border: 1px solid var(--border); border-radius: 6px; font-family: Consolas, Monaco, monospace; font-size: 12px; overflow-x: auto; max-height: 520px; overflow-y: auto; }}
    .code-line {{ display: flex; align-items: baseline; padding: 1px 8px; white-space: pre; }}
    .line-target {{ background: #ffebe9; border-left: 3px solid #cf222e; }}
    .line-guard {{ background: #dafbe1; border-left: 3px solid #1a7f37; }}
    .ln {{ color: #8c959f; width: 34px; flex-shrink: 0; user-select: none; }}
    .lc {{ flex: 1; }}
    .line-tag {{ margin-left: 10px; font-size: 11px; padding: 0 6px; border-radius: 10px; }}
    .tag-target {{ background: #cf222e; color: #fff; }}
    .tag-guard {{ background: #1a7f37; color: #fff; }}
    .stage-box {{ background: #fff; border: 1px solid #d8dee4; border-radius: 6px; padding: 9px 11px; margin-bottom: 9px; }}
    .stage-title {{ font-weight: 600; margin-bottom: 4px; display: flex; justify-content: space-between; align-items: center; }}
    .detail-block {{ margin-top: 5px; font-size: 13px; }}
    .warn-line {{ margin-top: 5px; color: var(--fail-fg); font-weight: 600; }}
    .pill {{ display: inline-block; padding: 2px 8px; border-radius: 12px; font-size: 12px; font-weight: 600; }}
    .pill-pass {{ background: var(--pass-bg); color: var(--pass-fg); }}
    .pill-fail {{ background: var(--fail-bg); color: var(--fail-fg); }}
    .pill-warn {{ background: var(--warn-bg); color: var(--warn-fg); }}
    .pill-info {{ background: var(--info-bg); color: var(--info-fg); }}
    .pill-neutral {{ background: var(--neutral-bg); color: var(--neutral-fg); }}
    .assert-row {{ padding: 7px 10px; border-radius: 6px; margin-bottom: 6px; border: 1px solid var(--border); background: #fff; }}
    .assert-fail {{ border-color: #ff8182; background: #fff8f7; }}
    .assistant-details {{ margin-top: 12px; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; background: #fff; }}
    .assistant-details summary {{ cursor: pointer; font-weight: 600; color: #0969da; }}
    .assistant-body {{ margin-top: 10px; padding-top: 8px; border-top: 1px dashed var(--border); }}
    .human-panel {{ margin-top: 12px; background: #ffffff; }}
    .verdict-row {{ display: flex; gap: 18px; margin-bottom: 10px; font-weight: 600; }}
    .reason-row {{ display: flex; gap: 10px; flex-wrap: wrap; }}
    .reason-row input[type="text"] {{ flex: 1; min-width: 280px; padding: 7px 10px; border: 1px solid var(--border); border-radius: 6px; font-size: 13.5px; }}
    .reason-row button {{ padding: 8px 14px; border: 1px solid #1f883d; background: #1f883d; color: #fff; border-radius: 6px; cursor: pointer; font-weight: 600; }}
    .reason-row button:hover {{ background: #1a7f37; }}
    .draft-status {{ margin-top: 8px; font-size: 13px; }}
    .draft-preview {{ margin-top: 8px; background: #f6f8fa; border: 1px solid var(--border); border-radius: 6px; padding: 10px; font-size: 12px; overflow-x: auto; }}
    .panel, .meta-grid > div, .scenario-card, .assistant-details, .assistant-body {{
      min-width: 0; overflow-wrap: anywhere;
    }}
    pre {{ white-space:pre-wrap; overflow-wrap:anywhere; }}
    .outcomes {{ display:grid; grid-template-columns:1fr 1fr; gap:12px; margin:10px 0; }}
    table {{ width:100%; border-collapse:collapse; }} th,td {{ text-align:left; padding:4px; border-bottom:1px solid var(--border); }}
    summary {{cursor:pointer}} .raw-record {{padding:10px 0}}
    @media(max-width:600px) {{ body {{padding:8px}} .card-header {{display:block;overflow-wrap:anywhere}} .reason-row input[type=text] {{min-width:0;width:100%}} }}
  </style>
</head>
<body>
  <div class="container">
    <h1>稳定性推演工作台 · 一页本地复核视图</h1>
    <div class="banner">
      <b>运行边界：</b>{html.escape(str(meta.get("offline_stub_notice", "")))}
      <span class="pill {"pill-warn" if run_incomplete else ("pill-pass" if all_passed else "pill-fail")}" style="margin-left:8px;">
        整轮硬断言：{"证据不足 / 运行异常" if run_incomplete else ("全绿通过" if all_passed else "存在变红失败")}
      </span>
    </div>

    <div class="meta-grid">
      <div><b>原仓 Git Commit</b><br/><code>{html.escape(str(meta.get("origin_repo_git_commit", "")))}</code></div>
      <div><b>运行时间戳</b><br/><code>{html.escape(str(meta.get("timestamp", "")))}</code></div>
      <div><b>运行模式 / 故障开关</b><br/><code>{html.escape(str(meta.get("run_mode", "")))}</code> / <code>{html.escape(str(meta.get("fault_mode", "")))}</code></div>
      <div><b>有效模型标识</b><br/>
        B2：<code>{html.escape(str(models.get("primary", "")))}</code><br/>
        B2A：<code>{html.escape(str(models.get("adversary", "")))}</code>
      </div>
    </div>

    <div class="meta-grid"><div><b>模型调用汇总</b><br>{" · ".join(call_summary)}</div>{replay_html}</div>
    {scenarios_html}

    <div class="panel">
      <h3>已知未验证点与结论边界</h3>
      <ul>{unverified_li}</ul>
    </div>
  </div>

  <script type="application/json" id="run-result">{_safe_json_for_script(run_result)}</script>
  <script>
    const RUN_PAYLOAD = {_safe_json_for_script(client_payload)};

    function storageKey(sid) {{
      return "hitl_pilot_review_" + RUN_PAYLOAD.metadata.timestamp + "_" + sid;
    }}

    function restoreSavedReviews() {{
      RUN_PAYLOAD.scenarios.forEach((sc, idx) => {{
        try {{
          const raw = localStorage.getItem(storageKey(sc.scenario_id));
          if (!raw) return;
          const saved = JSON.parse(raw);
          const radios = document.querySelectorAll('input[name="verdict-' + idx + '"]');
          radios.forEach(r => {{ if (r.value === saved.human_verdict) r.checked = true; }});
          const reasonEl = document.getElementById("reason-" + idx);
          if (reasonEl && saved.human_reason) reasonEl.value = saved.human_reason;
        }} catch (_) {{}}
      }});
    }}

    function saveDraft(idx) {{
      const sc = RUN_PAYLOAD.scenarios[idx];
      const selected = document.querySelector('input[name="verdict-' + idx + '"]:checked');
      const reasonEl = document.getElementById("reason-" + idx);
      const statusEl = document.getElementById("draft-status-" + idx);
      const previewEl = document.getElementById("draft-preview-" + idx);

      if (!selected) {{
        statusEl.innerHTML = '<span class="pill pill-fail">请先选择人工判定（通过 / 不通过 / 证据不足）</span>';
        return;
      }}
      const reason = (reasonEl.value || "").trim();
      if (!reason) {{
        statusEl.innerHTML = '<span class="pill pill-fail">请填写一句简短判定理由后再保存草稿</span>';
        return;
      }}

      const safeName = "draft_" + sc.scenario_id.replace(/[^A-Za-z0-9_-]+/g, "_") + ".json";
      const draft = {{
        ...sc.draft,
        created_at: new Date().toISOString(),
        human_verdict: selected.value,
        human_reason: reason,
        replay_command: {_safe_json_for_script(replay_prefix)} + safeName
      }};

      try {{
        localStorage.setItem(storageKey(sc.scenario_id), JSON.stringify(draft));
      }} catch (_) {{}}

      const text = JSON.stringify(draft, null, 2);
      previewEl.textContent = text;
      previewEl.style.display = "block";

      const blob = new Blob([text], {{ type: "application/json;charset=utf-8" }});
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = safeName;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);

      statusEl.innerHTML = '<span class="pill pill-pass">已触发回归草稿下载：<code>' + safeName + '</code>（在下载目录打开 PowerShell，执行预览中的 replay_command 复跑）</span>';
    }}

    restoreSavedReviews();
  </script>
</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(page_html, encoding="utf-8")
    return output_path
