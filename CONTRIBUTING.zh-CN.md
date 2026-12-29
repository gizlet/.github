# 参与贡献 Gizlet 开源项目

[English](CONTRIBUTING.md)

感谢你关注并愿意参与 **Gizlet** 开源项目的贡献！

本贡献政策适用于 **`github.com/gizlet` 组织下的所有开源仓库**。涉及特定硬件或专项要求的仓库（例如 [`gizlet/os`](https://github.com/gizlet/os/blob/main/CONTRIBUTING.zh-CN.md)）会在此通用政策之上补充仓库级细则。

---

## 外部贡献的处理方式

我们欢迎你在 Gizlet 各开源仓库中提交 **Pull Request** 和 **Issue**。对于外部 PR，我们采用**与 Issue 类似的方式**处理——将其作为改动提案与参考实现，而不是直接合并外部 fork 分支。

### 为什么不直接合并外部 PR

Gizlet 仓库的构建、测试与代码审查运行在**本地 / 自建 Runner** 上。出于安全与流程一致性考虑，来自 fork 的外部 PR 不会自动触发 CI，也**不会被直接合并**。

### PR 可能会长期处于 Pending 状态

所有外部 PR **都可能会处于 pending 状态**，**不会及时地直接合并**。提交 PR 后会进入我们的筛选队列，等待维护者排期处理。

### AI 筛选、内部重提 PR 与 `Co-authored-by` 署名

1. **AI 筛选与重新 Review：** 维护者会使用内部 AI 工作流对收到的 Pull Request 和 Issue 进行筛选和重新审查。
2. **修复并由内部重新发起 PR：** 如果你的 PR（或 Issue）中包含有用的思路、修复或实现，我们会在内部修复相关问题并按项目规范整理，然后**由我们在仓库内部分支重新发起一个新的 PR**，完整走一遍内部审核流程（包括自建 CI、`Codex Code Review` 与维护者审查等）。
3. **保留原作者署名（`Co-authored-by`）：** 内部 PR 合并时，我们会在提交信息中通过 **`Co-authored-by`**（`Co-authored-by: Name <email>`）将原作者署名为共同作者（GitHub 会将其计入你的贡献记录），并在关闭原外部 PR 时附上对应的内部 PR / 合入链接。
4. **无用 PR 直接关闭：** 如果 PR 中没有任何有用的内容（例如未经验证的猜测性修改、破坏性或低价值改动、垃圾 PR 等），我们会**直接关闭**。

---

## 如何让你的 PR / Issue 更容易被采纳

由于我们会以内部重审并重提 PR 的方式合入改动，清晰的意图与真实的验证信息比反复 rebase 更重要：

- **讲清问题与动机：** 说明你遇到了什么问题或希望解决什么需求，以及为什么这样改。
- **附上验证信息：** 尽量提供复现步骤、本地测试结果、日志、截图或真机硬件信息。
- **保持改动聚焦：** 只围绕当前问题做必要修改；若目标仓库包含 `AGENTS.md`，建议一并了解仓库的核心约束。
- **仓库专项指南：** 如需向 `gizlet/os` 贡献掌机板级适配或新 SoC 移植，请同时阅读 [`gizlet/os/CONTRIBUTING.zh-CN.md`](https://github.com/gizlet/os/blob/main/CONTRIBUTING.zh-CN.md)（[English](https://github.com/gizlet/os/blob/main/CONTRIBUTING.md)）。

---

## 署名与许可证说明

- **共同作者署名：** 添加 `Co-authored-by` 时，我们会使用你 PR 提交中的作者名与邮箱（若隐藏了真实邮箱，则使用 GitHub noreply 邮箱）。
- **开源许可：** 向 Gizlet 仓库提交 Pull Request、补丁或代码片段，即表示你同意你的贡献（包括经我们审查、修复并以 `Co-authored-by` 署名重新通过内部 PR 合入的改动）按照对应仓库的开源许可证发布。
