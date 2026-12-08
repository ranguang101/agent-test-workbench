# 稳定性推演测试工作台

使用公开 AndroidX 正负样本对运行稳定性推演，沿 B1.5 分诊、B2 初筛与证据门、B2A 反证和 B4 发布门禁定位首次偏离。在复核页核对源码、断言和阶段记录后，可填写人工判定并下载草稿复跑。[基线复核页](evidence/phase1/baseline/review.html) · [一期实施方案](docs/稳定性推演测试工作台一期实施方案.md)

## 文件与证据

| 路径 | 用途 |
|---|---|
| `pilot_runner.py` | 挂接原仓调度，生成每次运行的 `run_result.json` 和自包含 `review.html` |
| `review_builder.py`、`test_assistant.py` | 离线复核页、跑前提示、跑后诊断与人工草稿导出 |
| `draft_contract.py`、`draft.schema.json` | 浏览器与 CLI 共用的草稿契约与复跑校验 |
| `pyproject.toml`、`tests/test_pilot_workbench.py` | 项目配置与开发回归测试 |
| `tests/edge_review.mjs` | 用 Node.js 22+ 驱动本机 Edge，实际展开页面、点选判定并下载草稿 |
| `docs/`、`reference/pilot-codex/` | 方案、试点报告与选型参考 |
| `evidence/phase1/`、`SHA256SUMS.txt` | 一期入选证据与按原始字节计算的 SHA-256 清单 |
| `runs/` | 忽略的本地运行目录 |
| `agent_bridge.py`、`bridge_inputs.py` | 二期题卷、回执校验与本地 Git / Diff 输入 |
| [二期实施方案](docs/稳定性推演测试工作台二期实施方案.md) | 步进文件桥协议与无标签评估口径 |
| [ai-test-workbench](skills/ai-test-workbench/SKILL.md) | 反重力关键字唤起与独立审查流程的仓内真源 |

## 在 Windows PowerShell 复现

以下命令从项目根目录执行。开发自测包含真实 Edge 下载，封板时为 26 项通过，退出码 0。每个外部命令的退出码可用 `$LASTEXITCODE` 查看。

```powershell
Set-Location D:\agent-test-workbench
$PY = "D:\android-gerrit-stability-review\.venv\Scripts\python.exe"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:EDGE_PATH = "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"
& $PY -X utf8 -m pytest -q D:\agent-test-workbench\tests
& $PY -X utf8 pilot_runner.py --output-dir runs/baseline
& $PY -X utf8 pilot_runner.py --no-assistant --output-dir runs/baseline_no_assistant

foreach ($fault in "b2_miss_positive","b2a_false_reject","neg_false_positive") {
    & $PY -X utf8 pilot_runner.py --fault $fault --output-dir "runs/fault_$fault"
}
```

两次基线预期返回 0。三个故障各返回 1，首个偏离分别是 B2 漏掉正例、B2A 错误推翻正例、B2 为负例产生原始目标候选。负例误报随后被 B2A 判为 `REJECTED`，原仓锁四保留 `low/needs_review` 交人工复核。

### 用真实 Edge 下载并复跑

```powershell
$edgeRun = "runs/edge_check"
& $PY -X utf8 pilot_runner.py --fault b2a_false_reject --output-dir "$edgeRun/source"
node tests/edge_review.mjs $edgeRun
$draft = (Get-Content -Raw -Encoding utf8 "$edgeRun/edge-observation.json" | ConvertFrom-Json).download
& $PY -X utf8 pilot_runner.py --draft $draft --output-dir "$edgeRun/replay"
```

原运行、浏览器检查和复跑预期依次返回 1、0、1。入选套件保留浏览器实际下载的原始字节，以及原运行和复跑各自的 JSON 与 HTML。[浏览器观察记录](evidence/phase1/browser_draft_replay/edge-observation.json) · [下载草稿](evidence/phase1/browser_draft_replay/downloaded_draft.json) · [复跑结果](evidence/phase1/browser_draft_replay/replay/run_result.json)

### 使用助手与检查拒连

```powershell
$inputRun = "runs/fault_b2a_false_reject/run_result.json"
& $PY -X utf8 test_assistant.py pre-run
& $PY -X utf8 test_assistant.py post-run --input $inputRun
& $PY -X utf8 test_assistant.py save-draft --input $inputRun --scenario OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS --verdict 不通过 --reason "目标 CR-1 被错误推翻" --output runs/cli_draft.json
& $PY -X utf8 pilot_runner.py --mode real
```

前三条返回 0。最后一条拒绝非离线模式，返回 2。Runner 的 **0** 表示试点断言全过，**1** 表示至少一条试点断言失败，**2** 表示输入或模式无效、阶段运行异常或关键证据不足。

## 如何解读结果

B4 的 `strong_selfcheck` 为实际计算。`knowledge_archive`、`hotspot_files`、`antipatterns`、`metrics_json`、`cross_version`、`sqlite_synced` 均标为「前提未提供」。最终 `BLOCKED` 不单独作为高危阻断生效证明；核对目标规则、证据行、反证凭证与锁四后的有效等级。

一期只检验公开双例的离线取证和人工复跑链路。简化替身对守卫条件顺序敏感，结果不能外推为真实模型质量。靶标原仓 `D:\android-gerrit-stability-review` 的源码及数据库只读，历史讨论原件留存于 `C:\Users\admin\Desktop\aioutput\agent讨论`。一期历史封板提交为 `aac594b7`，当前清单保留当时的全部 16 个 `evidence/phase1/` 证据原件。

校验入选证据时按 [SHA256SUMS.txt](SHA256SUMS.txt) 所列相对路径读取原始文件字节。重新检出用于验签的副本时请关闭 Git 自动换行转换，例如克隆时使用 `git -c core.autocrlf=false clone`。再次运行会产生新的时间戳、调用耗时与下载路径，建议写入 `runs/`。

## 二期实战与草稿复跑

在反重力输入「使用 AI 测试能力，评估测试 D:\work\project 项目」，或只说「稳定性测试台」选择入口。仓内技能安装到 `C:/Users/admin/.gemini/config/skills/ai-test-workbench/SKILL.md`。模型由宿主调用，采用 Gemini 3.8 Flash 双独立子会话隔离（同厂商，非跨厂商异构）。运行汇总中的模型标识由宿主申报，真实调用可与宿主会话记录对照。

沿用上面的 PowerShell 解释器和环境设置。每轮选一组输入参数与新的运行目录。

```powershell
$dir = Join-Path 'D:/agent-test-workbench/runs' ([guid]::NewGuid().ToString())
$inputArgs = @('--git-repo', 'D:/work/project') # 工作区优先，干净时取 HEAD；可附 --commit HEAD~1..HEAD
# $inputArgs = @('--diff-file', 'D:/cases/change.diff', '--source-root', 'D:/work/project')
# $inputArgs = @('--scenario', 'public-all')
# $inputArgs = @('--draft', 'D:/cases/exploration-draft.json')
& $PY -X utf8 -B pilot_runner.py prepare --run-dir $dir @inputArgs
# 宿主先按题卷收集 B2 回执。若 prepare 指示 finalize，可直接跳到最后一步。
& $PY -X utf8 -B pilot_runner.py validate-b2 --run-dir $dir
# 依 next_step 完成一次修复与重新校验，或交独立 B2A 子会话反证。
& $PY -X utf8 -B pilot_runner.py finalize --run-dir $dir
```

本地项目和 Diff 使用无标签不变量，公开四例核对预设断言。复核页位于运行目录的 `report/review.html`。无标签草稿重新出卷时核对原输入摘要，一期离线草稿仍使用上文无子命令的 `--draft` 入口。
