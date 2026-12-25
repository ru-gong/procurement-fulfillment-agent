# 适配器扩展与部署指南

## 1. 接入你自己的外部服务

所有外部集成均集中在 `src/pfa/adapters/`，可按需替换：

### 1.1 LLM Provider（`src/pfa/adapters/llm/base.py`）
- **`MockLLMProvider`**：零密钥、确定性规则输出，用于本地演示与 CI 回归测试。
- **`OpenAICompatibleProvider`**：基于 Python 标准库 `urllib` 调用 `/chat/completions`（带 `response_format: json_object` + 本地严格 JSON Schema 校验），支持 OpenAI、Gemini OpenAI 兼容端点、本地 Ollama (`http://127.0.0.1:11434/v1`)、vLLM 等。通过环境变量（默认 `PFA_LLM_API_KEY`）读取密钥，绝不写入配置文件或日志。
- **`IsolatedCLIProvider`**：调用本地命令行模型代理（如隔离模式 CLI），自动剥离环境变量中的业务 API Key 与凭证路径，关闭工具/联网权限，并拒绝任何非纯文本工具调用事件。

### 1.2 Ledger Adapter（`src/pfa/adapters/ledger/base.py`）
- **`InMemoryLedgerAdapter`**：零外部依赖的本地 JSON/内存四表实现，适合单测和演示。
- **`FeishuLarkCLIAdapter`**：通过官方 `lark-cli` 读写飞书多维表格，强制核验 `profile` 与 `app_id` 一致性（禁止回退默认 profile），所有字段名均从 `config.json` 的 `field_map` 映射读取。
- 扩展 Airtable / Notion / PostgreSQL：继承 `LedgerAdapter` 实现 `list_records`、`get_record`、`create_record`、`update_record`、`find_by_field` 5 个方法即可。

### 1.3 IM Gateway Adapter（`src/pfa/adapters/im_gateway/base.py`）
- **`MockIMGatewayAdapter`**：内置内存群聊模拟器，支持未读角标推送、可控 OCR 版式抖动、发送回读和“发送超时未知结果”故障注入。
- **`RemoteHTTPGatewayAdapter`**：标准解耦外部通道协议（`POST /jobs` 提交读取/发送任务、`GET /jobs/{id}` 轮询终态回执、`ws://.../ws` 接收 `authed / subscribed / unread / pong` 事件），通过权限 `0600` 的独立密钥文件鉴权。
- 扩展企业微信 / 飞书外部群 / Slack / 邮件：实现 `IMGatewayAdapter` 的 `submit_read`、`poll_job`、`send_message`、`verify_readback` 方法即可。

---

## 2. 环境变量约定（全部统一使用 `PFA_` 前缀）

| 环境变量 | 说明 |
| --- | --- |
| `PFA_CONFIG_FILE` | 配置文件绝对路径（权限须为 `0600`） |
| `PFA_RUNTIME_DIR` | 本地私有运行目录绝对路径（自动强制 `0700` 且拒绝符号链接） |
| `PFA_LLM_API_KEY` | OpenAI 兼容模型接口密钥（可选，仅在使用 HTTP LLM Provider 时需要） |
| `PFA_IM_API_KEY_FILE` | 外部 IM 网关密钥文件绝对路径（权限 `0600`，不传入 LLM 子进程） |
| `PFA_IM_WS_URL` | 外部 IM 网关 WebSocket 地址（默认 `ws://127.0.0.1:8765/ws`） |
| `PFA_TARGET_GROUP` | Node.js 长连接守护监听的精确白名单群名 |
| `PFA_READ_SLOT_DIR` | 多群共享 FIFO 读取槽目录（权限 `0700`） |

---

## 3. 生产部署方式

仓库在 `deploy/` 下提供三套跨平台启动模板：

1. **Linux 7×24 服务器（推荐）**：使用 `deploy/systemd/pfa-coordinator.service` 与 `deploy/systemd/pfa-connector.service`，配合 `systemctl enable --now` 实现断电/重启自恢复。
2. **macOS 个人工作站**：使用 `deploy/launchd/org.pfa.coordinator.plist`，支持当前用户登录后自动拉起与优雅退出（注意：macOS 休眠或未登录期间暂停实时监听，唤醒后自动补查）。
3. **容器化运行**：使用 `deploy/docker-compose.yml` 挂载私有运行卷（`0700`）与只读配置卷。

### 开源前自检

提交或分发二次开发版本前，务必运行自动脱敏审计脚本，确保未混入真实企业信息、私网 IP、本机绝对路径或平台密钥：

```bash
python3 scripts/desensitize_audit.py
```
