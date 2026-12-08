---
name: ai-test-workbench
description: 使用 AI 测试能力对代码变更做稳定性复核。触发词包括「AI 测试能力」「ai测试能力」「aaai 测试能力」「评估测试...项目」「稳定性测试台」「唤醒推演测试」「推演评测」。
---

# 稳定性推演测试

首句已给项目、Diff 或草稿时直接选择输入。只唤起能力时，请用户从以下三项选择。

1. 评估本地项目或 UTF-8 Unified Diff。项目用 `--git-repo <目录>`，优先工作区变更，干净时取 HEAD；指定版本加 `--commit <版本或范围>`。补丁用 `--diff-file <文件>`，可附 `--source-root <目录>`。此类运行无预设金标。
2. 带标签公开回归使用 `--scenario all`（双例）或 `--scenario public-all`（四例）。
3. 人工草稿复跑。无标签草稿用 `prepare --draft <文件>` 重新出卷。一期离线草稿直接执行 `& $py -X utf8 -B pilot_runner.py --draft $draft --output-dir $dir`，随后查看复核页。

## 宿主执行步骤

只读访问被测工程。每次运行在工作台 runs 下使用新的空目录，所有题卷、回执与报告写入此处，禁止写入被测工程或冻结目录。Python 不调用外部付费 API。

```powershell
Set-Location D:/agent-test-workbench
$env:PYTHONDONTWRITEBYTECODE = '1'
$py = 'D:/android-gerrit-stability-review/.venv/Scripts/python.exe'
$dir = Join-Path 'D:/agent-test-workbench/runs' ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $dir -ErrorAction Stop | Out-Null
# 按用户目标设置参数，例如公开双例
$inputArgs = @('--scenario', 'all')
& $py -X utf8 -B pilot_runner.py prepare --run-dir $dir @inputArgs
```

1. 读取 prepare 摘要。若 next_step 为 finalize（B1.5 全部明确跳过），直接执行第 4 步。
2. **B2 初筛**。用 `invoke_subagent(TypeName="research", Model="flash", Role="B2 Stability Screener", ...)` 新建只读 Gemini 3.8 Flash 子会话，只向其提供本轮 b2_request.json 的读取权限。禁止读取 session.json、case_manifest.json、金标或其他材料。要求按 finding_schema 逐题返回纯 JSON，保留题号，仅申报实际审读路径 inspected_files，按锁三特征键提交 safe_explanations，按证据提交 findings。宿主计时，记录真实 duration_ms（逐题耗时依实测填写）、子会话 conversationId 作为 session_id、model_identity 为 antigravity-gemini::3.8-flash#b2，与 answers 一起写入 b2_response.json。无法取得所需计时、模型或会话凭证时报告缺口，禁止伪造回执。
3. **校验与独立反证**。执行 `& $py -X utf8 -B pilot_runner.py validate-b2 --run-dir $dir`。若 next_step 为 b2_repair，用 send_message 回到同一个 B2 子会话，仅提供 b2_repair_request.json，每题返回修正的 finding。宿主写 b2_repair_response.json，最多修复一轮，再执行 validate-b2。若 next_step 为 finalize，进入第 4 步。若为 b2a，用 `invoke_subagent(TypeName="research", Model="flash", Role="B2A Adversarial Verifier", ...)` 新建只读子会话，只准读取 b2a_request.json，禁止读取 b2_request.json、b2_response.json、session.json 或金标。两次 session_id 必须不同。要求默认假定初筛皆为误报，逐项检查 callchain、precondition、api_behavior、cross_change，按题号返回纯 JSON，包括 counter_dimensions、rationale 和 CONFIRMED / DOWNGRADED / REJECTED。降级附 final_grade 与已有证据 ID 的 adjustment_evidence_refs。宿主按 B2 相同计时口径写 b2a_response.json，使用新 conversationId 和 antigravity-gemini::3.8-flash#b2a。
4. **复核**。执行 `& $py -X utf8 -B pilot_runner.py finalize --run-dir $dir`。退出码 2 时报告最早的输入或证据错误。对退出码 0 或 1，给出可点击的 report/review.html 链接，概述分诊、B2 候选、锁一/锁三、B2A 确认/降级/驳回、锁四留存及 B4 七项来源。注明「Gemini 3.8 Flash 双独立子会话隔离，同厂商非跨厂商异构」。由用户在页面填写人工裁决与理由、导出回归草稿；业务接受由负责人决定。
