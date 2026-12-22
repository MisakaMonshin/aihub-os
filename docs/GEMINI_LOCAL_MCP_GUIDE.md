# Gemini Local MCP + Tailscale Funnel 加固版使用指南

> 面向 Windows 10/11 开发者的实战手册：将本地单个项目目录通过 **Streamable HTTP MCP + OAuth 2.1 (PKCE S256) + Tailscale Funnel** 安全挂载到 Gemini 网页端 / 桌面端 / 手机 App，并与 **AIHub-OSS** 本地网关（`:8787`）及命令行 Agent 协同工作。

---

## 1. 概述与架构

```mermaid
flowchart LR
    Gemini["Gemini 网页 / 桌面 / 手机 App\n（任务模式 · 单账号）"]
    Funnel["Tailscale Funnel\n（免费公网 HTTPS :443）"]
    Tray["mcp-tray.exe 无黑框托盘\n（启停 · 热切项目 · 一键吊销）"]
    Server["Node.js MCP 服务端\n（127.0.0.1:8788 · OAuth 2.1）"]
    Sandbox["受控项目沙箱\n（源码 + Git + GEMINI_TASK.md）"]
    LocalAgents["本地 IDE / CLI 代理\n（AIHub-OSS :8787 / Codex / Gemini CLI）"]

    Gemini -->|HTTPS POST /mcp| Funnel
    Funnel -->|代理至本机回环| Server
    Tray -->|stdin 生命周期托管| Server
    Server -->|16 个受控工具 · 无任意 Shell| Sandbox
    LocalAgents -->|并行读写与调试| Sandbox
```

**核心价值：**
- 把大段读代码、查 Git 历史、方案设计与轻量修改分流到 Gemini 独立额度，通过项目根目录的 `GEMINI_TASK.md` 与本地代理形成双端接力；
- 借助有时效、限次数的临时链接支持手机端上传参考图/文档、下载产物与在线安全预览；
- 零第三方闭源中继，所有凭证与项目访问完全掌握在自己本机。

---

## 2. 相对原教程的核心安全与兼容性加固

在原始社区方案基础上，结合真实联调踩坑完成了以下加固：

1. **端口隔离（避开 `:8787` 冲突）**
   - AIHub-OSS 本地 OpenAI 兼容网关（`openai_proxy.py`）默认占用 `127.0.0.1:8787`。
   - Gemini Local MCP 服务端默认改为监听 **`127.0.0.1:8788`**，Tailscale Funnel 对外依然映射为标准 `443` HTTPS，互不干扰。
2. **OAuth 2.1 + PKCE `S256` 与鉴权先于方法校验**
   - 对 `/mcp` 的所有请求**先做 Bearer 鉴权，再判断 HTTP 方法**：未授权的 `GET`、`HEAD`、`POST` 一律返回 `401 Unauthorized` + `WWW-Authenticate`（`HEAD` 返回空体）；已授权的 `GET`/`HEAD` 返回 `405 Method Not Allowed`。
   - 同步提供全部标准元数据端点：
     - `/.well-known/oauth-protected-resource`（及 `/mcp` 子路径）
     - `/.well-known/oauth-authorization-server`（及 `/mcp` 子路径）
     - `/.well-known/openid-configuration`
   - 仅对 `/mcp`、`/.well-known/*`、`/register`、`/oauth/token` 开放受控 CORS 预检（`OPTIONS -> 204`），**严禁给 `/local-admin/*` 添加 CORS 头**。
3. **令牌摘要落盘、防爆破限流与一键吊销**
   - `tokens.json` 仅持久化 Token 的 **SHA-256 摘要**（不存明文）；比较密钥一律使用定长哈希 + `crypto.timingSafeEqual`。
   - `/oauth/authorize` 实施登录失败限流：**5 次失败 / 15 分钟**返回 `429` + `Retry-After`，且忽略不可信的伪造 `X-Forwarded-For` 头。
   - 提供本机管理口 `POST /local-admin/revoke-all`，通过**回环地址 + 本机 `Host` + 拒绝代理转发头 + `X-Local-Admin-Secret`** 四重校验，支持托盘一键吊销全部 Token 与活跃临时链接。
4. **路径沙箱与受控工具集**
   - 使用 `realpathSync.native` 逐级校验目录链，拦截 `..` 穿越、符号链接/目录联接（junction）逃逸、多硬链接文件（`nlink !== 1`）、Windows 保留设备名（`CON`/`NUL`/`COM1` 等）以及 `~` 短名旁路。
   - 拒绝挂载驱动器根目录、系统目录（`Windows`、`Program Files`）、MCP 服务自身目录及自定义敏感保护目录；全局拦截 `.env`、`credentials.json`、`tokens.json`、`*.pem`、`*.key`、`*.info`、`.git/` 等敏感路径。
   - `git_commit` **严禁 `git add -A`**，强制要求显式白名单文件路径并使用 `--literal-pathspecs` 与 `core.hooksPath=NUL`。
   - `search_project_files` 在独立 Worker 线程运行并设超时（防 ReDoS）；`run_build_check` 仅执行固定语法/差异检查，**不开放任意 Shell 命令**。
5. **脱敏访问日志**
   - `access.log` 仅记录 `<时间> <方法> <pathname> -> <状态码> (<耗时>ms) ua=<截断UA>`，自动将临时链接随机 ID 打码为 `[redacted]`，**绝不记录 `Authorization`、Cookie、query 参数、密码或请求体**，超过 `512 KB` 自动截断。
6. **Windows 编码卫生（关键避坑）**
   - 常规源码 / JSON / Markdown / C#：确定性输出 **UTF-8 without BOM + LF**。
   - `.ps1` 脚本（需兼容 Windows PowerShell 5.1 时）：**UTF-8 with BOM + CRLF**。
   - **`.bat` / `.cmd` 启动器：严禁加 UTF-8 BOM！**（切勿使用 .NET 默认的 `[System.Text.Encoding]::UTF8`，它会写出 `EF BB BF`，导致 `cmd.exe` 将首行 `@echo off` 当成非法命令报错。）请始终使用无 BOM 的 `new UTF8Encoding(false)` + **CRLF**。

---

## 3. 16 个受控 MCP 工具一览

| 分类 | 工具 | 说明与安全约束 |
|---|---|---|
| **只读（4）** | `list_project_files`、`search_project_files`、`read_project_file`、`read_project_files` | 默认跳过 `node_modules`/`.git`/`__pycache__`/`.venv` 与二进制；正则搜索独立 Worker + 5s 超时 |
| **协作与维护（5）** | `write_task_note`、`patch_project_file`、`write_project_file`、`rename_project_file`、`delete_project_file` | `write_task_note` 仅写根目录 `GEMINI_TASK.md`；其余受写入白名单、大小/行数上限与原子写约束 |
| **Git 与检查（4）** | `get_git_diff`、`git_history`、`git_commit`、`run_build_check` | `git_commit` 仅提交显式安全路径，禁止 `git add -A`；`run_build_check` 无任意 Shell |
| **临时链接（3）** | `create_download_link`、`create_upload_link`、`create_preview_link` | 192 位随机 ID、自动过期/限次；上传限 20 MB 并做文件头魔数校验（PNG/JPEG/WebP/PDF/UTF-8）；预览带 `no-store`、`noindex` 与 sandbox CSP |

---

## 4. 分步部署与联调

### 4.1 准备前置环境（Windows）
- **Node.js 22+**、**Git**、**Tailscale**（若本机无 `winget`，请直接从 Tailscale 官网下载 Windows 安装包）。
- **无黑框托盘编译器**：Windows 自带 `.NET Framework 4.x csc.exe`（通常位于 `C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe`），无需额外安装 .NET SDK。
- 将 MCP 服务放在**独立目录**（例如 `D:\Tools\gemini-local-mcp`），不要放进业务项目仓库内。

### 4.2 配置 Tailscale Funnel（免费公网 HTTPS）
1. 登录 Tailscale 客户端（个人版免费）。
2. 打开 Tailscale 管理控制台 → `DNS`：
   - 确认 **`MagicDNS`** 已开启；
   - 点击 **`Enable HTTPS...`** 启用 HTTPS 证书。
3. 在 PowerShell 检测当前网络到各 DERP 中继的延迟（校园网 / 热点均可测）：
   ```powershell
   tailscale netcheck
   ```
   若直连东京/新加坡/香港中继延迟在 `50–120 ms` 左右，体验非常流畅。
4. 开启后台 Funnel 代理（映射本机 `8788` 端口）：
   ```powershell
   tailscale funnel --bg 8788
   tailscale funnel status
   ```
   记录输出的公网域名 `https://<your-device>.<tailnet>.ts.net`（**末尾不带 `/`**）。
   > **提示**：首次按提示打开授权链接启用 Funnel。若本机运行代理软件（如 Clash / Mihomo）且开启了 **TUN 模式**，请将 `+.ts.net`、`+.tailscale.com`、`100.64.0.0/10` 与 `tailscaled.exe` 加入直连/绕过规则，以免虚拟网卡路由冲突。

### 4.3 配置并启动本地托盘服务
在独立 MCP 目录的 `tray-settings.json` 中预配（示例路径请替换为你的实际项目）：

```json
{
  "projectDir": "D:\\Projects\\my-repo",
  "port": 8788,
  "publicUrl": "https://<your-device>.<tailnet>.ts.net",
  "autoStopEnabled": true
}
```

运行无 BOM 的 `.bat` 启动器拉起 `mcp-tray.exe`（默认开启「1 小时后自动停止」）。双击右下角托盘图标可查看并一键复制：`MCP URL`、`LOGIN_PASSWORD`、`CLIENT_ID`、`CLIENT_SECRET`。

### 4.4 公网连通性自检
```powershell
curl.exe -i https://<your-device>.<tailnet>.ts.net/mcp
curl.exe -s https://<your-device>.<tailnet>.ts.net/.well-known/oauth-protected-resource
curl.exe -i -X POST https://<your-device>.<tailnet>.ts.net/local-admin/revoke-all
```
预期结果：
- `/mcp` 返回 **`401 Unauthorized`** 并带 `WWW-Authenticate` 头；
- `/.well-known/oauth-protected-resource` 返回 **`200 OK`** 且 `resource` 匹配 `https://<your-device>.<tailnet>.ts.net/mcp`；
- 公网请求 `/local-admin/revoke-all` 返回 **`403 Forbidden`**。

### 4.5 在 Gemini 中绑定与授权
1. 打开 Gemini → `设置 → 关联应用 → + 自定义`。
2. `MCP 服务器网址` 填入：`https://<your-device>.<tailnet>.ts.net/mcp`（**无末尾 `/`**）。
3. **重要实测提示**：若留空客户端凭证直接点连接提示「请验证网址，然后重试」，且 `access.log` 显示 Google 读完 `oauth-authorization-server` 后未发起 `POST /register`，请展开 **「其他设置 / 高级选项」**，填入托盘窗口中的 **`CLIENT_ID`** 与 **`CLIENT_SECRET`**。
4. 点击连接 → 跳转本地暗色登录页 → 粘贴托盘中的 **`LOGIN_PASSWORD`** 确认授权。
5. 连接成功后，**切到「任务模式」**发送测试指令：
   ```text
   @Gemini Local Mcp 列出项目根目录文件
   ```

### 4.6 权限与合规建议
- **始终允许**：只读 4 工具、`write_task_note`、`run_build_check`、`create_download_link`、`create_preview_link`。
- **每次询问**：`patch_project_file`、`write_project_file`、`rename_project_file`、`delete_project_file`、`git_commit`、`create_upload_link`。
- **单账号合规使用**：使用官方自定义 MCP 入口绑定单账号正常合规；不建议照搬“多号轮换薅额度”的做法，以免触发平台风控。
- **平时收尾**：不用时右键托盘点 `停止 MCP 并退出`（默认 1 小时也会自动停）；如需连公网入口一并关闭，执行：
  ```powershell
  tailscale funnel --https=443 off
  ```

### 4.7 关于官方 `@google/gemini-cli` 的重要踩坑说明（个人 OAuth 已退场）
> **实测避坑（2026-12）**：Google 已停止旧版 `@google/gemini-cli` 对**个人账号（Free / Google AI Pro / Google AI Ultra）**的 `Sign in with Google` 登录支持——浏览器虽然会显示「身份验证成功」，但终端会报错：
> `This client is no longer supported for Gemini Code Assist for individuals. To continue using Gemini, please migrate to the Antigravity suite of products: https://antigravity.google`

因此：
- **个人账号用户**：无需再安装旧版 `@google/gemini-cli`，直接通过本文的 **Gemini 网页/App + `Gemini Local Mcp`** 配合 `GEMINI_TASK.md` 文件信箱接力，与 **Antigravity** 协同即可吃满独立额度。
- **持有 API Key 或企业/Cloud 许可的用户**：仍可使用 `npm install -g @google/gemini-cli`，并选择 **Gemini API Key** 或配置 `GOOGLE_CLOUD_PROJECT`（Vertex AI / Enterprise）认证。

---

## 5. 校园网 vs 手机热点选择建议

- **主力优先校园网**：Tailscale Funnel 是电脑主动出站连接 DERP 中继（TLS/443），不需要公网 IP 或路由器端口映射；先用 `tailscale netcheck` 确认延迟即可。
- **应急切手机热点**：纯代码/Diff/JSON 交互非常省流量（高频用一整天通常仅 `10–50 MB`），只要避免用临时链接传输大视频或大型数据集即可；注意关闭手机热点自动休眠。

---

## 6. 高频排障速查

| 现象 | 常见原因 | 解决方案 |
|---|---|---|
| Gemini 提示「无法访问 MCP 服务器」 | 服务端未支持 `HEAD /mcp` 空体 `401`、Funnel 未启或与 Clash TUN 冲突 | 确认 `tailscale funnel status` 正常、`HEAD /mcp` 返回空体 `401`，必要时把 `*.ts.net` 加入代理直连规则 |
| Gemini 提示「请验证网址，然后重试」 | 读完 `oauth-authorization-server` 后未走 DCR | 查看 `access.log`；展开「其他设置」填入托盘里的 `CLIENT_ID` 与 `CLIENT_SECRET` 重试 |
| 浏览器访问 `/mcp` 返回 `405` | 服务端先校验 HTTP 方法再校验鉴权 | 调整中间件顺序：**Bearer 鉴权必须在 HTTP Method 校验之前** |
| 访问 `/mcp` 返回 `502` | Funnel 运行中，但本地 `8788` 服务未起 | 启动 `mcp-tray.exe` 或检查托盘「最近错误」面板 |
| `.bat` 双击闪退/首行乱码报错 | `.bat` 含 UTF-8 BOM（`EF BB BF`） | 重新以 **UTF-8 without BOM + CRLF** 输出启动器 |
| Gemini 报「工具调用配额已用尽（剩余 0 次）」 | 未切换对话模式 | 在 Gemini 输入界面切换至 **「任务模式」** |

---

## 7. 参考资料与致谢（References & Credits）

- **原始思路与基础实操教程（致谢原作者）**：
  - B 站作者 **`幽幽子的消失`**：[《Gemini 桌面端直连本地项目（MCP）保姆级实操手册》](https://www.bilibili.com/opus/1275808756756643846)（`cv54134789`）
- **官方文档与协议标准**：
  - Tailscale Funnel CLI 文档：https://tailscale.com/docs/reference/tailscale-cli/funnel
  - Model Context Protocol 规范（Streamable HTTP & Authorization）：https://modelcontextprotocol.io/
  - Google 官方 Gemini CLI（`@google/gemini-cli`）：https://github.com/google-gemini/gemini-cli
