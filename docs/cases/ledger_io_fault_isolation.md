# 上游已成功，账本写盘失败为何不能重试

## 业务风险

上游可能已经计费或执行了有副作用的操作。如果把本地记账异常当成上游失败，路由器就可能再次发起请求，导致重复计费、重复执行，还可能误将健康模型列入冷却名单。

## 故障注入设计与关键断言

`scripts/router.py` 的 `route_query()`（380 行）在解析成功响应后，将 `ledger.record_success()` 和 `ledger.record_call()` 放在独立的 `try` 块中（440–465 行）。捕获 `OSError` 后仍记录成功尝试并返回结果（467–497 行）。这样写盘错误就不会落入外层异常处理，触发降级和失败登记（500–525 行）。

`tests/test_router_and_ledger.py` 第 71–99 行的 `test_route_query_cooldown_demotion_and_ledger_io_isolation` 用临时状态目录和固定时间 `t0` 测试 `pro` 路由。

| 环节 | 注入或断言 | 验证目标 |
| --- | --- | --- |
| 上游限流（84–88 行） | `_FakeHub.dispatch()` 记录每次调用，遇到 `xai` 抛出 `RuntimeError("HTTP 429 rate limit")`，其余返回成功 | 触发一次正常降级 |
| 账本故障（90–94 行） | 将 `router.ledger.record_call` 替换为抛出 `OSError("disk full")` 的 mock | 在备用模型成功后模拟写盘失败 |
| 返回结果（95–96 行） | `res["platform"] == "deepseek"`，`res["fallback_from"] == ["xai:grok-3-mini"]` | 保留成功结果，降级来源只有首个模型 |
| 调用次数（97 行） | `len(hub.calls) == 2` | 一次限流、一次成功，没有第三次调用 |
| 冷却熔断（98–99 行） | 在 `t0 + 5s` 重新解析候选，排除 `("xai", "grok-3-mini")` | 限流模型仍处于冷却期 |

## 一键复跑

```bash
python -B -m unittest tests.test_router_and_ledger -v
```

## 适用边界

这是离线 mock 测试。它只注入调用账本写入异常，健康状态仍可写入。真实磁盘写满可能同时影响冷却状态持久化。该测试也未覆盖并发压力或丢失账目的补写。

## 面试 20 秒总结

我让首个模型报 429，备用模型成功，再让账本写入报磁盘满。关键断言是总共只调用两次，且五秒后首个模型仍在冷却。这样既验证了限流会触发降级，也验证了记账失败不会让成功请求重复计费。
