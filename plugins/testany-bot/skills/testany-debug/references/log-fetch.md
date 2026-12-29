# 日志和附件读取：支持格式与限制

仅在需要 execution/dry run 日志或执行附件时读取。本页及 `../scripts/safe_log_fetch.py` 不适用于其他 API，
尤其不能用日志路径白名单猜测 Credential Safe 的端点。

## 输入与调用

保存当前工具返回的顶层请求对象到本轮受保护文件，或通过 stdin 传入。不要执行文件内容，
不要把真实请求头写进示例、Git、命令行参数或共享报告。下面是假值：

已有本地请求文件时直接传 `--payload`，不要为检查格式把原始值打印进工具输出；仅看 helper
的脱敏校验结果。原始连接器响应若已包含秘密，不能声称本 helper 能追溯清除宿主日志。

```json
{
  "method": "GET",
  "url": "https://00000000-0000-4000-8000-000000000001.tr.env1.testany.com.cn/api/v2/logproxy/view?execution_id=EXAMPLE",
  "headers": {"X-Testany-Runtime-Proof": "EXAMPLE", "X-Request-ID": "EXAMPLE", "X-Correlation-ID": "EXAMPLE"}
}
```

字段来自当前工具响应：`url` 或 `logUrl`、可选 `headers`；也支持旧版 MCP 只给的 `curlCommand`。
同时有 `url` 和 `headers` 时不解析 `curlCommand`；两个 URL 字段不一致则拒绝。旧版 MCP 才有的 `sign` 字段不用来猜认证格式。

脚本按形状认主机，不列环境名：`<运行环境 UUID>.tr.<一段环境名>.testany.com.cn`，以及原有的
`<一段>.tr.testany.io`、`<一段>.tr.testany.com.cn`。**`--expected-host` 里环境那一段，取自用户平时打开的门户地址，
不许从返回的地址里抄。**路径只有
`/api/v2/logproxy/view`、`/api/v2/logproxy/artifacts`，以及旧版 MCP 用的 `/api/v2/logproxy/internal/view`。

curl 兼容集合（只用于没有 `headers` 的旧响应）：单个 `curl` 或 `/usr/bin/curl`、一个 HTTPS URL、GET
（默认或 `-X GET` / `--request GET`）、`-H` / `--header`、`--url`、`-s` / `-S` / `-f` 及其组合。
不支持 shell 展开、额外命令、配置文件、输出路径、上传/body、代理、TLS 放宽、`-L` 或未知选项。
HTTP transport header 和重复 header 被拒绝。

从当前宿主提供的 skill 路径解析 helper 的**绝对路径**，从已授权 runtime/部署配置确定
`--expected-host`。不通过从不可信 URL 提取主机来「验证」它自己。默认仅校验，输出不含
请求头、完整 URL 或 header 值。下载须同时显式给 `--fetch --output <新文件>`；输出文件权限
为 0600，不覆盖已有文件。宿主禁止网络时只校验，不尝试绕过。

## HTTP 行为与失败

只构造 HTTPS GET，使用默认验证证书的 TLS context；不读 curlrc、不用环境代理，不跟随
任何 3xx（包括同主机重定向）。合法重定向需由上游提供新的、与已授权目标一致的直接
请求，不能放宽为任意域或转发旧认证信息。非 200、压缩响应、网络失败或超限均报告未获取。

上限：最大 500 MiB；120 秒没有新数据算断；合计最多 30 分钟（观察预算不是硬实时保证）。不自动重试。
下载直接写入新文件；失败时不留半截文件。失败时脚本以非零码退出，在 stderr 给出 `status`、
`error_code`、`message`（运行环境不在线时的原话）、`seconds` 和 `meaning`，不含请求头和 URL。

离线测试覆盖合法请求、命令链、错主机、重定向、header 注入、大小与保密；没有真实请求
样本时只声明支持上述语法，不能声称所有 Testany 部署均已验证。失败时不回退执行原始字符串。
