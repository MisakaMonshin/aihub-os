# 本地代理启动成功，按 Quickstart 请求却返回 401

## 现象

旧版 Quickstart 第 3 步（`4efabea`，README 第 98–108 行）启动代理后直接发起聊天请求。预期收到流式回复，实际因缺少 `Authorization` 在路由前就收到 HTTP 401。

## 根因定位

核对 `scripts/openai_proxy.py` 后发现，README 第 48 行对命令行启动的描述准确，Quickstart 漏掉了客户端传令牌这一步。

- `main()`（491–515 行）调用 `load_env()` 后，若 `AIHUB_PROXY_API_KEY` 未设置或仅含空白，默认用 `secrets.token_urlsafe(32)` 生成临时令牌，写入当前进程环境并打印完整请求头。另一个终端不会自动获得它。显式指定危险选项 `--allow-unauthenticated` 会关闭鉴权。
- 直接调用 `create_server()`（484–488 行）不会生成令牌。默认情况下，若服务进程仍缺少密钥，`_reject_if_untrusted()`（264–278 行）返回 401，提示 `Configure AIHUB_PROXY_API_KEY before use`。已设置密钥但请求头缺失或不匹配时也返回 401 并关闭连接。
- `do_GET()`（301–311 行）与 `do_POST()`（405–406 行）共用鉴权逻辑。`/v1/models` 直接读取本地模型列表，可单独验证鉴权。`_send_error_json()`（248–249 行）会脱敏错误消息，因此响应中出现 `<REDACTED>`。

## 最小修复方案

在 PowerShell 和 Bash 示例中为服务端和客户端设置相同的本地令牌。先带 Bearer 头查模型，再用同一请求头测试已配置上游密钥的聊天接口。

## 实测验收记录

用 `python -B` 在本地回环地址 `127.0.0.1:0` 绑定系统分配的端口，使用合成临时令牌，未加载真实上游密钥。两次请求均为 `GET /v1/models`，结束后已关闭服务并回收线程。

省略请求头时，状态、连接头和响应体如下。

```text
401 Unauthorized
Connection: close
{"error": {"message": "Invalid or missing Bearer <REDACTED>", "type": "unauthorized", "code": 401}}
```

带匹配的 Bearer 头时，脚本输出状态、模型总数和前三个 ID。

```text
200 OK
count= 13 sample= ['tier/free', 'tier/flash', 'tier/pro']
```

## 一键复跑现有测试

```bash
python -B -m unittest tests.test_proxy_and_mcp -v
```

## 面试 20 秒总结

代理启动时生成了令牌，但旧示例没有把它传给客户端。我选用无需上游密钥的模型列表接口，只改变请求头，就让 401 变成了 200。修复只涉及文档，保留了默认鉴权。
