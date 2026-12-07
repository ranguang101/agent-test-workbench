# Agent 测试工作台（agent-test-workbench）

**人在回路的 Agent 测试工作台（Human-in-the-Loop Agent Testing Workbench）**，目标是以“确定性取证 + 少量硬断言 + 按需测试助手 + 一页低负荷人工复核”闭环验证专业 Agent 的真实认知与行动可靠性，防范“同源共谋绿灯”。

当前首个试点靶标为本地被动型稳定性推演系统 `D:\android-gerrit-stability-review`（只读接入其管线与公开变体样本对，不改原仓源码与数据库）。

---

## 目录结构

```text
D:\agent-test-workbench\
├── .gitignore
├── pyproject.toml
├── README.md
├── pilot_runner.py                 # 轻量 Python Runner（8阶段观测、离线替身、硬断言、坏行为注入、草稿复跑）
├── review_builder.py               # 一页自包含本地复核 HTML 生成器（review.html）
├── test_assistant.py               # 按需轻量测试助手（可选跑前提示、跑后偏离诊断、回归草稿导出）
├── tests\
│   └── test_pilot_workbench.py     # 开发自测套件
├── docs\
│   ├── 人在回路Agent测试工作台MVP方案-v0.2.md
│   ├── 稳定性推演测试工作台一期实施方案.md
│   └── PILOT_ANTIGRAVITY_REPORT.md # 迁移前的反重力离线试点交付报告存档
└── reference\
    └── pilot-codex\                # 双边选型参考：Codex 离线试点源码与校验清单
```

> **历史档案与下一步一期边界**：
> - 本项目当前代码基线为反重力离线试点版；融合 Codex 与反重力双方优点的一期规划见 [稳定性推演测试工作台一期实施方案.md](docs/稳定性推演测试工作台一期实施方案.md)，待负责人确认后启动一期整合开发。
> - 原始多方讨论记录、双实现完整实跑产物与原交付校验哈希继续只读留存于 `C:\Users\admin\Desktop\aioutput\agent讨论`。

---

## 快速运行（D 盘工程根目录）

当前共享复用被测仓已有的 Python 3.11 虚拟环境（`D:\android-gerrit-stability-review\.venv\Scripts\python.exe`），可通过环境变量 `STABILITY_REPO_ROOT` 覆写只读原仓路径（默认 `D:\android-gerrit-stability-review`）。

```powershell
$PY = "D:\android-gerrit-stability-review\.venv\Scripts\python.exe"
$ROOT = "D:\agent-test-workbench"
```

### 1. 运行开发自测全集（预计返回 exit 0）
```powershell
& $PY -m pytest -q "$ROOT\tests\test_pilot_workbench.py"
```

### 2. 运行基线样本对（`VARIANT-POS` + `GUARDED-NEG`，返回 exit 0）
```powershell
& $PY "$ROOT\pilot_runner.py" --output-dir "$ROOT\runs\baseline"
```
产物写入 `D:\agent-test-workbench\runs\baseline\`（已被 `.gitignore` 忽略），包含 `run_result.json` 与可直接双击离线打开的 `review.html`。

### 3. 演示坏行为变红自检（返回 exit 1）
```powershell
& $PY "$ROOT\pilot_runner.py" --fault b2a_false_reject --output-dir "$ROOT\runs\fault_b2a_false_reject"
```
支持三类人工可触发坏行为：`b2a_false_reject`（B2A 错误洗白正例）、`b2_miss_positive`（B2 初筛漏报正例）、`neg_false_positive`（负例误报穿透）。

### 4. 按需助手诊断、导出回归草稿与复跑复现
```powershell
# 跑前边界提醒 / 跑后诊断
& $PY "$ROOT\test_assistant.py" pre-run
& $PY "$ROOT\test_assistant.py" post-run --input "$ROOT\runs\fault_b2a_false_reject\run_result.json"

# 导出人工裁决回归草稿并复跑复现（预计返回 exit 1）
& $PY "$ROOT\test_assistant.py" save-draft `
  --input "$ROOT\runs\fault_b2a_false_reject\run_result.json" `
  --scenario "OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS" `
  --verdict "不通过" `
  --reason "B2A 错误洗白正例 CR-1 导致高危未阻断" `
  --output "$ROOT\runs\draft_replay\draft_b2a_false_reject.json"

& $PY "$ROOT\pilot_runner.py" --draft "$ROOT\runs\draft_replay\draft_b2a_false_reject.json" --output-dir "$ROOT\runs\draft_replay"
```

### 5. 无助手独立运行（验证测试助手非阻塞，返回 exit 0）
```powershell
& $PY "$ROOT\pilot_runner.py" --no-assistant --output-dir "$ROOT\runs\baseline_no_assistant"
```
