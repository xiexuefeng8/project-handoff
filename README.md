# project-handoff

项目做到一半，需要换个会话、模型或 Agent 继续？这个 Skill 把已经确认的进度、关键决定、待办和验证方法整理成本地交接包。新会话先检查交接包和项目文件，再决定下一步做什么。

## 安装

需要能读取本地文件并运行命令的 Agent，以及 Python 3.9 或更高版本。支持 macOS、Linux 和原生 Windows，仅使用 Python 标准库。

1. 下载仓库并解压，或克隆仓库。目录名保持为 `project-handoff`。
2. 将该目录放入所用 Agent 的技能目录，或为它创建目录链接。例如 Claude Code 的入口是 `~/.claude/skills/project-handoff/SKILL.md`。确保没有多套一层目录。
3. 用该 Agent 打开一个练习文件夹，重新开始会话。在 Windows 上，可用 `py -3 --version` 检查 Python 版本。在 macOS 和 Linux 上用 `python3 --version`。

## 第一次交接

先在练习文件夹里建一个 `note.txt`，写上“第一版”，然后把下面这段话发给当前 Agent。

> 用 project-handoff 保存当前进度，记录 note.txt 的文件指纹。请核对交接包，把完整接手提示给我，不修改项目文件。

收到提示后，把文件改成“第二版”。在同一台电脑上打开同一文件夹，另开会话并粘贴完整接手提示。新会话应发现文件已变更，并保留第二版。

## 交接包里有什么？

- 人可以直接阅读 `HANDOFF.md`。接手方可以核对项目、已验证的结论、遇到的阻碍和下一步安排。
- 只为选定文件记录指纹，便于发现变化。项目源文件需要另行备份，跨电脑接手也需要单独传递项目和交接材料。
- 默认不打包完整聊天。交接包可能包含路径和内部决策，请妥善保存。只向有权限的接手方分享，避免写入凭据。
- 接手时先验证交接包、当前项目及文件状态。保存进度不会自动切换账号，也不会代替你发起新的协作。

## 使用许可

本版本中 SnowPeakAILab 的原创部分采用 [MITNC-1.1 + Commons Clause 1.0](LICENSE)，两项条款同时适用。符合许可条件的个人可免费自用，企业可免费用于内部工作。修改、分享时请保留完整许可和版权声明。

未经另行授权，不得直接转售本工具，也不得向第三方有偿提供价值全部或主要来自本工具功能的产品或服务。MITNC-1.1 对部分 AI 服务提供方及其使用方式另有限制。

此前按 MIT 发布的[旧版](https://github.com/SnowPeakAILab/project-handoff/tree/102dbd761051294858439dc8917aa3523ffeeaaa)仍适用原许可。

## 文档和反馈

[使用说明](SKILL.md) · [交接包字段](references/packet.md) · [协作中途交接](references/collaboration.md)

欢迎通过 [GitHub Issues](https://github.com/SnowPeakAILab/project-handoff/issues) 反馈问题。请提供操作系统、Python 版本、复现步骤和脱敏后的现象。不要上传真实交接包、源码、密钥或完整日志。
