---
name: verify-before-finish
description: 完成修改前的强制验证关卡：禁止凭记忆或旧日志宣称“全部通过/已修好”，必须在最后一次编辑后重新运行语法检查、相关测试与环境状态核对，如实报告通过范围与受限未测项。
---

# 交付前强验证协议（Verify Before Finish）

核心原则：**任何断言都必须有“最后一次编辑之后”的实跑输出支撑**。

## 必检清单

1. **最后改动后重跑**：如果在跑完测试后又修改了哪怕 1 行代码或配置，旧测试结果立即作废，必须重跑一遍受影响的校验。
2. **语法与静态自检**：
   - Python（沙箱内用 `-B` 避免写 `.pyc`）：`python -B -c "import ast; ..."` + 单元测试 / `--help` / `--offline`；
   - Node.js Sidecar / 脚本：`node --check <file.mjs>`；
   - JSON 配置（`hooks.json`、`mcp_config.json`、`plugin.json`）：用 `json.loads()` 严格校验语法（Antigravity 部分 hooks 异常配置会直接阻断执行）。
3. **如实标注范围与局限**：
   - 使用了 mock 的单元测试，必须写明哪些部分被 mock 替代；
   - 因沙箱网络隔离（如 `WinError 10013`）或跨目录权限（`PermissionError`）未能联机实测的部分，必须单列“未实测项 + 用户在普通 PowerShell 可执行的一键验证命令”。
4. **脱敏自检**：检查 `git diff` / `--status` 输出 / 笔记文档，确保没有任何 Token、Cookie、`enc:*` 密文或私钥字段落盘或打印。
