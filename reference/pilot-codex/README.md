# 稳定性推演离线试点 · Codex 实现

首轮使用 AndroidX 公开夹具中的 `VARIANT-POS` 与 `GUARDED-NEG`。Runner 将夹具构造成新增文件 Diff，走原仓调度器执行 B0 到 B5。在 B1.5、B2、B2A、B4 返回时保存阶段结果，最后单独保存流水线报告。样本的判定预期来自夹具清单。B2 和 B2A 使用原仓的固定离线替身，正例的脚本响应引用实际源代码锚点。

## 运行

在 `pilot-codex` 目录下运行。默认读取 `D:/android-gerrit-stability-review`，可用 `--repo` 指定另一份工作副本。

```powershell
$pilotPython = 'D:/android-gerrit-stability-review/.venv/Scripts/python.exe'
& $pilotPython -X utf8 -B .\run.py --plan
& $pilotPython -X utf8 -B .\run.py
& $pilotPython -X utf8 -B .\run.py --fault omit-positive
& $pilotPython -X utf8 -B .\run.py --draft '浏览器下载的草稿.json'
```

打开命令输出的 `review.html`。切换样本后可展开原始阶段记录或按需查看本地规则提示。选定判定并填写理由后，保存按钮会下载 JSON 回归草稿。Runner 可以按草稿重跑相同样本和故障模式。运行产物写在 `runs/`，不需要启动 Web 服务。

返回码 `0` 表示试点断言均通过，`1` 表示至少一条试点断言失败，`2` 表示部分运行证据不足或输入无效。刻意漏报的演示预期返回 `1`。

## 已验证的结果

| 运行 | 正例 | 负例 |
| --- | --- | --- |
| [基线](runs/20261207T094339.997723Z-none/review.html) | B2 命中 CR-1，B2A 确认，最终报告保留，4 条断言通过 | B2 无候选，B2A 未触发，4 条断言通过 |
| [刻意漏报](runs/20261207T094339.997723Z-omit-positive/review.html) | B2 漏报，B2A 未触发，最终报告缺少目标 Finding，3 条断言变红 | 4 条断言仍通过 |
| [复跑下载的草稿](runs/20261207T094437.455707Z-omit-positive/review.html) | 只运行正例，复现相同 3 条失败 | 草稿选定的是正例 |

使用 Edge 验证了样本切换、阶段展示、助手默认折叠、必填理由和 JSON 草稿下载，并检查了桌面与窄屏布局。源码与入选证据的摘要列在 `SHA256SUMS.txt`。

## 证据边界

- 试点直接调用调度器。离线场景没有加载发布归档、知识库和生产 SQLite，两例的 B4 发布门禁都按原规则阻断。复核页显示真实阻断项，试点断言单独判定。
- B2 与 B2A 的实际标识均为 `mock::…`。离线正例在纯 Diff 模式下发生原流程的凭证降级，B2A 仍保留目标 Finding。此结果验证取证和人工复核流程，真实模型判断质量需授权后另跑。
- 后续真实模型接入点位于 Runner 构造调度器时注入的两个 provider。首轮只有固定离线 provider，未运行 Android 运行时、Gerrit 或模型端点。
- 这是开发自检记录。人工业务判定与双方固定候选后的横向复核由后续评审完成。
