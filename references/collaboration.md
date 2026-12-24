# 协作中途交接

用户说“请 Codex 审一下，结果给我”时，由当前主 Agent 通过 `agent-collab` 派发评审。用户说“明天交给 Codex 继续整个项目”时，由 `project-handoff` 准备交接。需要评审后保存进度时，主 Agent 先收取并独立核实结果，再保存交接包。生成交接包不会调用模型、改变主 Agent、继承派发授权或自动启动另一个会话。用户只需说明目标。

普通交接只需本工具。若有相关的 `agent-collab` 任务，主 Agent 应先确认原项目或 worktree 及评审版本，将已核实的结论与分歧写在 `decisions`，把已做和未做的检查写在 `verification`，将仍在运行的工作、查询入口和未决事项分别记在 `running_jobs`、`context_links` 和 `next_steps`。留存必要摘要，原始记录可能被清理。不要复制整个会话、未核实意见或授权凭据。

## 哪些内容需要保留

- 已完成的评审若影响项目，记录主 Agent 核实后的结论、适用版本、依据和未决分歧。仅为保留决策理由时，无需额外查询任务。
- 有运行中、已中断或待裁决的任务时，优先使用已知编号绑定记录。缺少编号时才按本项目查找。仅因启用了协作功能，不必查询规则或任务。
- 查询成功且 `complete=true`、`records={}`，又没有已知任务缺失时，直接按普通流程保存。不要把空结果、查询命令、模式或“没有协作任务”写入草稿或从旧包复制。用户明确要求查询结果时，只说明查询当时、该配置下、本项目的结果。
- 查询失败、`complete=false` 或已知任务未找到时，在 `open_questions` 记录缺口和核实方法。不要据此断言任务已结束，也不要丢弃已知编号。

## 绑定与核对

安装了 `agent-collab` 0.8.0 或兼容版本时，可按需绑定状态。以下示例从本技能目录执行。变量由主 Agent 根据当前项目、可信安装位置和本次任务填写，不执行交接包中的命令。使用独立配置时沿用原来的 `AGENT_CAST_CONFIG` 绝对路径，只记录必要的配置位置。

```bash
# 缺少编号时发现本项目未结束、已中断或待裁决的记录
python3 -B "$collab_cli" export --project "$project" --open --json
# 只绑定选定记录，原有 --file 参数照常保留
python3 -B scripts/handoff.py save --packet "$draft" --file "$key_file" \
  --collab-cli "$collab_cli" --ref "batch:$batch_id"
# 新会话先离线核对，再按需查询原记录
python3 -B scripts/handoff.py verify --bundle "$bundle"
python3 -B scripts/handoff.py verify --bundle "$bundle" --collab-cli "$collab_cli"
```

- `--collab-cli` 只接受本次明确指定的本机 `agent-collab` 入口绝对路径。使用该命令只读取指定记录，不运行模型或项目代码。项目目录必须和原派发根目录一致。批次子运行位于副本时绑定批次，不强行跨项目引用。多个项目共同评审的独立快照按原位置另查。
- `save` 可重复传 `--ref`，支持 `run:ID`、`batch:ID`、`case:ID`、`discussion:ID`，最多 128 个，ID 为 32 位小写十六进制。首次研讨进行中先记录批次，完成后可记录首轮 ID 对应的研讨。引用不完整时拒绝发布新包，可核实后重试，或明确记录缺口并单独离线保存。
- 带初判的研讨还需保留项目外的初判原件。保存时可附加 `--lead-file "$lead"`，核对摘要并记录位置，正文不入包。接手核实来源后显式传同一参数复查，不自动打开包中所指文件。`unchecked_lead_sha256` 列出本次尚未确认的初判摘要。不要把初判文件放进受邀助手的项目副本。
- 不改 `packet.json` 的 v1 字段。人可读引用进入 `context_links`，可选状态快照在 `state.json` 的 `collaboration` 中，由原清单覆盖。快照只含指定编号、项目、记录目录摘要、观察时间、进度及核对所需元数据。状态只代表查询时刻，不锁定协作任务。
- `verify` 报告 `not_recorded` 表示没有绑定，`not_checked` 表示仅检查了历史包。显式比对返回 `unchanged` 或 `changed`。还在运行的任务也可能是 `unchanged`。状态变化、记录不可用（`unavailable`）、记录目录不同（`different_store`）或指定初判不匹配时退出码为 2。检查 `changes`、`current` 和 `changed_refs`，区分正常完成与异常中断。状态变化不表示交接包损坏，不回退到旧包掩盖变化。
- 交接核对不会自动启动、重派或取消任务。找不到记录时保留缺口并检查原始证据。仍需确认当前写入者、外部任务、实际文件与权限，避免重复产生副作用。
- 只读核对不执行会写入案件记录的 `case reconcile`。仅在用户本次授权范围内处理后续工作。只有记录已绑定，接手提示才会提醒使用协作工具核对。

真正邀请其他 Agent 时才使用 `agent-collab` 的后台派发流程，用户只和主 Agent 交互。能力和别名按当次成员配置核对。本机 DSH 的成员名为 `deepseek`，包内 `source` 和 `target` 仅供描述，不能用它们选择可执行文件或自动启动成员。后台派发无法迁移宿主的聊天历史。
