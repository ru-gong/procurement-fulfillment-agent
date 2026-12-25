# Procurement Fulfillment Agent (PFA)

> **零第三方核心依赖、默认失效关闭（Fail-Closed）、强制人工逐条审批（Human-in-the-Loop）的 AI 采购履行与供应商交付跟单编排引擎。**

[English README](README.en.md) | [架构设计](docs/architecture.md) | [通用跟单规则](docs/fulfillment-rules.md) | [Schema 契约](docs/schema-contracts.md) | [适配器与部署指南](docs/adapters-and-deployment.md) | [安全与合规政策](SECURITY.md)

---

## 为什么做这套系统

制造业与硬件团队的采购交付跟单高度依赖跨企业沟通群、表格台账和内部研发协作，直接让大模型自主发消息或改台账存在四类高频事故：

1. **越权外发与承诺失控**：模型被群聊内容诱导（Prompt Injection），在未经批准时接受延期、改料或额外费用。
2. **超时重发轰炸供应商**：网络抖动导致发送结果未知，普通重试队列向供应商重复发催货消息。
3. **无稳定消息 ID 下的漏读与误吞**：部分外部通道缺少全局递增消息 ID，简单容错容易把 `1 0` 合并成 `10` 或吞掉交期变更。
4. **“进程在线”掩盖业务停摆**：心跳正常、长连接在线，但正文对齐卡死或台账写回未提交，团队误以为跟单仍在运转。

**Procurement Fulfillment Agent** 将这些实战教训沉淀为确定性状态机与可插拔适配器架构：

- **核心零依赖**：核心协调、状态机、审批门、对齐算法、PNG 像素校验与测试全部基于 **Python 3 标准库**；外部长连接守护基于 **Node.js 22+ 原生 ESM**，无第三方 pip/npm 运行依赖，无需 Redis/Celery。
- **六阶段完整闭环**：接手申请鉴权 → 内部交接与七项就绪校验 → 多群采集/对齐/扇出与台账回读 → 隔离 LLM 分析与负责人逐条审批 → 发运后研发实收确认结案 → 分级阻塞升级（2h/24h）与业务导向汇报（09:30 / 21:00）。
- **物理级安全隔离**：监听、分析、审批绑定与受控发送彼此解耦；LLM 进程无工具、无凭据、无写库权限；所有供应商消息绑定 SHA-256 指纹并执行“临发复核 + 未知结果熔断”。

---

## 架构总览

```mermaid
flowchart LR
  subgraph Collab["协作主档与内部机器人"]
    Ledger["多维表格 / 4 表关联主档"]
    Bot["专用内部机器人 (单聊收发)"]
  end

  subgraph Core["本地协调与安全引擎 (Python 3 stdlib + SQLite WAL)"]
    Store["SQLite WAL 10 表状态机"]
    Intake["受理鉴权与七项就绪门"]
    Gate["审批指纹门与未知结果熔断"]
    Closeout["研发收货闭环与阻塞升级"]
    AI["隔离 LLM Provider (JSON Schema 强校验)"]
  end

  subgraph External["外部供应商沟通接入层"]
    WS["Node.js WS 长连接守护"]
    Slot["FIFO 全局共享读取槽"]
    Align["有界窗口与受控 OCR 对齐"]
    Dispatch["独立受控发送通道"]
  end

  Ledger -->|"60s 发现申请"| Intake
  Bot <-->|"长连接 + 历史补漏"| Core
  WS -->|"未读推送 / 30m 补查"| Slot
  Slot --> Align -->|"同群多批次扇出"| Store
  Core <-->|"脱敏最小上下文"| AI
  Core -->|"写前重读 + 写后回读"| Ledger
  Core --> Gate -->|"仅人工逐条批准"| Dispatch
  Dispatch -->|"发送回读校验"| Align
  Closeout --> Bot
```

---

## 5 分钟零配置体验（端到端 Mock 演示）

仅需 **Python 3.10+**（可选 Node.js 22+ 运行 JS 守护测试），无需配置任何外部密钥或聊天账号：

```bash
# 1. 运行端到端虚拟业务演示（涵盖 6 个阶段全流程）
PYTHONPATH=src python3 examples/mock_e2e_demo.py

# 2. 运行全部 Python 离线单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 3. 运行 Node.js 长连接事件存储与接收器测试（需 Node 22+）
node --test tests/js/*.test.mjs

# 4. 运行开源前自动脱敏与密钥审计脚本
python3 scripts/desensitize_audit.py
```

演示脚本会使用虚拟公司 **Acme Electronics**、虚拟定制件供应商 **Vendor-Alpha** 与虚拟标准件供应商 **Vendor-Beta**，完整跑通：

1. 受理授权申请与七项确定性就绪核验；
2. 采购商务明确确认 `CONFIRM HANDOFF V1`（普通“收到”不触发启动）；
3. 供应商群消息带 OCR 版式噪声的窗口对齐与数值变化拦截；
4. 隔离 LLM 拟稿 → 独立事实复核 → SHA-256 审批指纹绑定 → 改稿旧版失效 → 获批后临发复核与发送回读；
5. 模拟网络超时触发“未知结果熔断（严禁自动重发）”；
6. 整批签收后向授权研发人员发送内部收货问询，并按连续回复自动分单结案；
7. 2h/24h 阻塞升级判定、五项真实验收恢复校验与业务导向晨报过滤。

---

## 目录结构

```text
procurement-fulfillment-agent/
├── LICENSE                         # Apache-2.0 协议
├── SECURITY.md                     # 安全边界与第三方 IM 合规声明
├── config/config.example.json      # 全参数化配置模板（字段映射、时段、适配器）
├── docs/                           # 架构设计、通用跟单规则、Schema 契约与部署文档
├── schemas/                        # 9 份 LLM 结构化输出 JSON Schema
├── src/pfa/
│   ├── core/                       # SQLite WAL 状态机、安全原语、工作日历、基线链、业务规则
│   ├── adapters/                   # 三大标准适配器：llm / ledger / im_gateway（含 Mock 与参考实现）
│   ├── connector/                  # Node.js WS 接收守护 + FIFO 读取槽 + 有界 OCR 对齐 + PNG 像素校验 + 批次扇出
│   ├── bridge/                     # 内部机器人收件、断流补漏、多单路由与歧义澄清、审批指纹门、审计发件箱
│   └── coordinator/                # 受理就绪门、逐条审批与临发熔断、研发收货闭环、阻塞升级、分层汇报与主引擎
├── deploy/                         # Linux systemd / macOS launchd / Docker Compose 模板
├── examples/mock_e2e_demo.py       # 零配置端到端演示
├── tests/                          # Python + Node.js 离线单元测试
└── scripts/desensitize_audit.py    # 敏感信息与耦合自动审计工具
```

---

## 核心适配器（接你自己的系统）

系统通过三个轻量接口解耦外部依赖，详见 [适配器与部署指南](docs/adapters-and-deployment.md)：

| 适配器 | 内置实现 | 扩展方向 |
| --- | --- | --- |
| `LLMProvider` | `MockLLMProvider`、`OpenAICompatibleProvider`（纯 `urllib`，兼容 OpenAI / Gemini OpenAI 兼容层 / Ollama / vLLM）、`IsolatedCLIProvider` | 任意支持 JSON Schema 输出的模型 API 或隔离 CLI |
| `LedgerAdapter` | `InMemoryLedgerAdapter`、`FeishuLarkCLIAdapter`（全字段名可配置映射） | 飞书多维表格、Airtable、Notion、PostgreSQL |
| `IMGatewayAdapter` | `MockIMGatewayAdapter`、`RemoteHTTPGatewayAdapter`（WS + 异步 HTTP 协议契约） | 企业微信官方 API、飞书外部群、Slack、邮件网关 |

---

## 合规与安全提示

- 本项目**不包含**任何第三方即时通讯软件的逆向工程、本地数据库解密或绕过登录控制代码；所有外部通道均通过标准网关契约接入。
- 生产环境使用前，请务必阅读 [SECURITY.md](SECURITY.md) 与 [通用跟单规则](docs/fulfillment-rules.md)，保持“人工逐条审批”和“未知发送结果不自动重发”默认开启。

## License

Apache License 2.0 — 详见 [LICENSE](LICENSE)。
