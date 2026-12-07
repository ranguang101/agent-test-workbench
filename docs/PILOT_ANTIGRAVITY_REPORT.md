# 稳定性推演人在回路测试工作台（离线试点）施工交付报告

- TASK_ID: AGENT-STABILITY-PILOT-DUAL-20261207
- MESSAGE_ID: AGENT_PILOT_BUILD_01A24B65
- STATUS: submitted_with_gaps
- OWNER_REPO_COMMIT: d2c49f061ef1313fc5c8ea6d942918e8b5c5dca1

---

## 一、交付范围与设计取舍摘要

按照 `v0.2` 极简方案与双边背靠背独立试点约定，在 `C:/Users/admin/Desktop/aioutput/agent讨论/pilot-antigravity` 内独立完成稳定性推演工作台离线试点实现，**原仓 `D:/android-gerrit-stability-review` 源码与数据库保持 100% 只读零修改，现有 `人在回路Agent测试工作台MVP方案-v0.2.md` 未作任何修改，未访问 `pilot-codex`，未连接真实大模型或外送样本**。

### 四模块落地与零侵入观测设计
1. **轻量 Python Runner（`pilot_runner.py`）**：
   - 采用继承原仓调度器的 `ObservingOrchestrator(StabilityPipelineOrchestrator)` 与外层代理 `RecordingLLMProvider(LLMProvider)`，在不修改原仓一个字节的前提下，**100% 穿过原仓 8 个强制阶段**，并真实采集每阶段的调用次数、B2 初筛/B2.5 物理锁状态、B2A 裁决证据与 B4 关闸项。
   - 每次单样本运行均在隔离临时目录写入当前样本源码，挂载原仓 `LocalSourceInspector`，避免触发纯 Diff 降级，并显式传递 `context={"inspected_files": [repo_path]}` 以真实满足负例 0 Finding 时的锁一（工作量证明）检查；`archive_context` 仅置 6 项归档前提为 `pass`，`strong_selfcheck` 保留由原仓 `B4GateStage` 真实计算。
   - 内置 4 条确定性硬断言（`A1_triage_entered_b2`、`A2_*`、`A3_*`、`A4_b4_and_final_consistent`）与三类人工可触发坏行为开关（`b2a_false_reject`、`b2_miss_positive`、`neg_false_positive`），支持回归草稿 `--draft` 复跑。
2. **按需轻量测试助手（`test_assistant.py`）**：
   - 单一非阻塞模块，提供 `pre-run`（跑前边界提醒）、`post-run`（首次偏离阶段与一句话定位）及 `save-draft`（导出可复跑回归草稿 JSON）。实测 `--no-assistant` 下 Runner 可完全独立运行。
3. **一页本地复核视图（`review_builder.py` → `review.html`）**：
   - 单页完全自包含离线 HTML，一屏并排呈现带行号高亮的源码/Diff 与事先业务预期、四段流水线证据、硬断言结果、原仓 commit/时间戳/模型/场景/运行模式元数据；按需测试助手放入默认折叠 `<details>` 防锚定；人工裁决保留 `通过 / 不通过 / 证据不足` + 一句话理由 + 一键保存回归草稿 JSON（支持 Blob 下载与页面内预览及 `localStorage` 留存）。
4. **开发自测与实跑说明（`tests/test_pilot_workbench.py`、`README.md`）**：
   - 7 个离线自测用例验证零网络隔离、防预期标签泄漏、8 阶段真实穿透、三类坏行为变红、助手非阻塞与草稿复跑及 HTML 结构完整性。

---

## 二、真实经过阶段、离线模型替身与隔离说明

### 1. 真实经过的原仓阶段清单
正例与负例每次执行均真实穿过原仓 `MANDATORY_STAGE_CLASSES` 全部 8 个阶段：
`B0_PREFLIGHT → B1_INGESTION → B1_5_TRIAGE → B2_SCREENING → B2A_ADVERSARIAL → B3_CROSS_CHANGE → B4_GATE → B5_REPORT`。

### 2. 离线模型替身说明（仅证明工作台闭环）
- **Primary B2 替身**：`OfflinePrimaryB2Stub`（`mock::offline-pilot-primary-b2`）
- **Adversary B2A 替身**：`OfflineAdversaryB2AStub`（`mock::offline-pilot-adversary-b2a`）
- **无标签泄漏约束**：两个替身**只读解析 `diff_text` 的 `+` 变更行**，分析可空共享元素过渡构造 `TransitionEffect(...)` 之前是否存在支配性早退 `return` 保护，绝不读取 `sample_id`、`filename` 或 `expected` 字段（已通过独立匿名文件与换 ID 单测 `test_stub_ignores_sample_id_and_filename` 核验）。
- **结论边界**：所有离线运行结论仅证明工作台取证、硬断言变红与回归草稿复跑闭环有效，**不代表真实大模型在实际代码上的稳定性发现能力，亦不据此断言 B2A 总体有增益**。

### 3. 开发自检发现的原仓真实约束纠偏
首次执行自测时，原仓真实 `B2.5` 阶段（`core/validator.py` `validate_l5`）立即拦截并触发重试报错：`L5: 高危 CRASH 项且等级为 high 时，review_status 严禁标记为 'normal'，必须标记为 needs_review、conflict 或 insufficient_evidence`。随即将 `OfflinePrimaryB2Stub` 高危候选初始 `review_status` 修正为 `ReviewStatus.NEEDS_REVIEW`，复跑全部自测与实跑均按原仓真值契约通过。

---

## 三、开发自测命令、退出码与物理观测结果

统一使用原仓已有解释器 `D:\android-gerrit-stability-review\.venv\Scripts\python.exe` 执行：

| 检查项 | 命令摘要 | 退出码 | 关键观测事实 |
|---|---|---|---|
| **开发自测全集** | `python -m pytest -q "...\pilot-antigravity\tests\test_pilot_workbench.py"` | `0` | `7 passed in 0.72s`（含外网 socket 禁连 fixture、无标签泄漏、8 阶段穿过、3 类坏行为变红、草稿复跑、HTML 核验） |
| **基线双例实跑** | `python pilot_runner.py --output-dir "...\runs\baseline"` | `0` | `all_assertions_passed=true`；正例 B2 命中 `CR-1@L35`，B2A `call_count=1` 维持 `CONFIRMED`，最终 `BLOCKED`；负例 B2 过滤 0 候选，B2A `call_count=0`（明确标 `未触发`），最终 `PASS` |
| **坏行为变红演示** | `python pilot_runner.py --fault b2a_false_reject --output-dir "...\runs\fault_b2a_false_reject"` | `1`（stdout `"exit_code": 1`, `FAULT_EXIT=1`） | 正例 `CR-1` 被 B2A 错判 `REJECTED` 后触发锁四降至 `low / needs_review`，最终报告误输出 `PASS`；硬断言 `A3_pos_b2a_confirmed` 与 `A4_b4_and_final_consistent` 真实变红 |
| **导出回归草稿** | `python test_assistant.py save-draft --input "...\runs\fault_b2a_false_reject\run_result.json" --scenario "OSS-ANDROIDX-SHARED-TRANSITION-001-VARIANT-POS" --verdict "不通过" --reason "..." --output "...\runs\draft_replay\draft_b2a_false_reject.json"` | `0` | 生成 `hitl_regression_draft_v1` 草稿，`first_divergence_stage="B2A_ADVERSARIAL"` |
| **草稿复跑复现** | `python pilot_runner.py --draft "...\runs\draft_replay\draft_b2a_false_reject.json" --output-dir "...\runs\draft_replay"` | `1` | `run_mode="offline_draft_replay"`，稳定复现相同 `A3_pos_b2a_confirmed` / `A4_b4_and_final_consistent` 红灯失败 |
| **无助手独立运行** | `python pilot_runner.py --no-assistant --output-dir "...\runs\baseline_no_assistant"` | `0` | `all_assertions_passed=true`，`assistant.enabled=false`，验证测试助手非阻塞 |
| **助手提示与诊断 CLI** | `test_assistant.py pre-run` & `post-run` | `0` | 输出跑前边界提问及逐场景首次偏离阶段定位 |
| **原仓与方案保护核验** | `git -C "D:\android-gerrit-stability-review" status --short` 及 `Get-Item` | `0` | 原仓仅存在开工前原有的 `?? .claude/` 与 `?? .construction-runs/`，零新增/修改文件；`人在回路Agent测试工作台MVP方案-v0.2.md` 仍为 `8976` 字节未改 |

---

## 四、已知未验证点 (`known_gaps`)

1. **未接入真实模型端点**：遵循首轮 A 离线授权，未连接任何外部或本地真实大模型，真模型在 `VARIANT-POS` / `GUARDED-NEG` 上的实际误报/漏报率、多次采样方差与同构偏差尚未实测。
2. **不构成 B2A 总体增益结论**：当前样本对仅验证工作台取证、变红与复核沉淀闭环，不能据此断言 B2A 异构对抗总体有正增益。
3. **浏览器真实交互未自动化点测**：`review.html` 已通过静态结构、JS 脚本片段及默认折叠属性核验，未启动浏览器引擎模拟点击单选按钮与下载草稿（草稿复跑链路已通过 CLI 实跑验证）。

---

## 五、固定候选文件清单及校验值

以下清单统计 `pilot-antigravity` 目录下除缓存目录（`__pycache__`、`.pytest_cache`）及本报告自身外的全部 14 个候选文件（字节数与原始字节 SHA-256 均在全部运行完成后实测生成）：

| 相对路径 | 字节数 | SHA-256 |
|---|---:|---|
| `README.md` | 3698 | `d97bf4eb56a2f2163852094fad9d258ecf151a943daa6fc9b6f00d63589352c6` |
| `pilot_runner.py` | 35074 | `21c634bddb2c98bf0b4b69447295fa3cf106d1d88a8b58b6c7c6bf23882697ed` |
| `review_builder.py` | 23655 | `db9deab512f201a1c558448d1782f6cf2305c504a44b3f54c5417b9646fc424c` |
| `test_assistant.py` | 11884 | `b1ba3df2d9d7a354caaa7e8d05238bc6e8e4347322e0150872d38345c0c16177` |
| `tests/test_pilot_workbench.py` | 9262 | `4e344e0ae7ec7634213308a0898b06fe8f81f97d60fd1ad2a78093104f3276cd` |
| `runs/baseline/review.html` | 38617 | `bfe06a05c76a51cb82da5b507f1166cc3d13be12c565fd768a2109943d24b99c` |
| `runs/baseline/run_result.json` | 23556 | `f3ce048030692326a83ea508ff364590e3c691aeab0f4dcf5a84c93ecdb0b369` |
| `runs/baseline_no_assistant/review.html` | 36788 | `cbfd1c0304d5cde95289bee165567964248844c20bb9603ec4000dd6dbeea1a8` |
| `runs/baseline_no_assistant/run_result.json` | 21313 | `9ccfcba664c217654e6640a0e1fe21cf9c609f9d414e193d75dd30baa51a6008` |
| `runs/draft_replay/draft_b2a_false_reject.json` | 1538 | `6f666995dd7b98dbe4522e31e72aea6ea3878e95bc05ae8cc3d97495a986f944` |
| `runs/draft_replay/review.html` | 25216 | `af8012ce05740320acf273ee262bf0b333449e3f325d31bb1aa9141b8c1a004e` |
| `runs/draft_replay/run_result.json` | 13985 | `c2a0f031cc9c0eb0f72f6b3e94a90ec1b8022040b6ec493143a92048e4f5c4c9` |
| `runs/fault_b2a_false_reject/review.html` | 38922 | `3d14c26d150bd808453e29d552799cfaa02e5cedbe628375e258c247a9848e19` |
| `runs/fault_b2a_false_reject/run_result.json` | 24008 | `23368b897a13a7c03479541d8beba92bef27c9c7b7832c3a1062231f0eaeed32` |
