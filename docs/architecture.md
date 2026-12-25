# 系统架构设计

本文档描述 `procurement-fulfillment-agent` 的分层架构、六阶段状态机、持久化数据模型、并发控制与安全隔离边界。

---

## 1. 设计原则

1. **数据面与控制面严格隔离**：聊天正文、OCR 文本、表格单元格与附件内容永远是不可信数据，绝不能改变授权、身份、配置路径或触发发送。
2. **模型推理与业务执行分离**：LLM 仅在无工具、无凭据的隔离环境中输出符合 JSON Schema 的结构化提案；所有状态流转、写表、发消息由确定性代码按规则核验后执行。
3. **默认失效关闭（Fail-Closed）**：配置缺失、身份不匹配、权限过宽（非 `0700/0600`）、符号链接路径、窗口无法对齐、发送结果未知时，一律暂停受影响动作并留痕待核，不静默降级或盲目重试。
4. **最小化运维复杂度**：单机 SQLite WAL + 原子 JSON 文件 + 零第三方核心依赖，即可支持多群、多批次、断电/重启幂等恢复。

---

## 2. 四层模块职责

```mermaid
flowchart TD
  L1["协作与外部通道层 (Adapters)"] --> L2["桥接与采集层 (bridge / connector)"]
  L2 --> L3["协调与状态机层 (coordinator)"]
  L3 --> L4["核心底座 (core: SQLite WAL / Calendar / Baseline / Rules)"]
```

- **`src/pfa/core/`**：配置加载与路径安全检查、SQLite WAL 10 表状态存储、时区工作日历、写前重读防人工覆盖基线链、业务策略常量。
- **`src/pfa/adapters/`**：三大抽象接口（`LLMProvider`、`LedgerAdapter`、`IMGatewayAdapter`），将模型、多维表格与外部群网关完全解耦。
- **`src/pfa/connector/`**：
  - `js/`（Node.js 原生 ESM）：WebSocket 未读事件监听（`receiver.mjs`）、持久化代次存储与死进程锁回收（`state.mjs`）、事件驱动 Worker 守护与 30 分钟兜底补查（`service.mjs`）。
  - Python 采集协调：全局 FIFO 共享读取槽（`read_slot.py`）、有界窗口对齐与受控 OCR 容错（`alignment.py`）、纯标准库无损 PNG 像素指纹校验（`png_pixels.py`）、同群多批次扇出（`group_worker.py`）。
- **`src/pfa/bridge/`**：专用内部机器人收件去重与断流历史补漏（`inbox.py`）、多申请路由/歧义澄清/负责人控制指令（`routing.py`）、带发送回读验证的内部发件箱（`outbox.py`）、无发送能力的供应商文案指纹审批门（`approval_gate.py`）。
- **`src/pfa/coordinator/`**：受理鉴权与七项就绪门（`intake.py`）、供应商逐条审批与临发熔断执行（`dispatch.py`）、发运后研发实收确认闭环（`receipt_closeout.py`）、2h/24h 持续阻塞升级与静默停摆守护（`escalation.py`）、21:00 业务日报与 09:30 业务导向晨报（`reporting.py`）、总编排引擎（`engine.py`）。

---

## 3. 六阶段业务状态机

```mermaid
stateDiagram-v2
  [*] --> submitted: 发现新申请记录
  submitted --> pending_authorization: 提交者不在白名单
  submitted --> intake_review: 授权交办人校验通过
  intake_review --> internal_handoff: 采购商务与目标群唯一定位
  internal_handoff --> awaiting_summary_confirm: 形成带版本号与SHA的交接摘要
  awaiting_summary_confirm --> activating: 采购商务明确确认摘要 + 七项就绪全通过
  activating --> tracking: 订阅+首轮核对+回读+持久化全部成功
  tracking --> paused: 负责人精确暂停指令
  paused --> tracking: 负责人精确恢复指令
  tracking --> receipt_closeout: 全量运单签收 或 整批发出满2自然日
  receipt_closeout --> completed: 授权研发明确确认收齐且无未决异常
  submitted --> withdrawn: 负责人撤回
  internal_handoff --> withdrawn: 负责人撤回
  tracking --> withdrawn: 负责人撤回
```

### 关键防误触发门槛

- **七项确定性就绪核验（`intake.py`）**：
  1. `batch_identity_verified`（批次与物料/型号/数量一致）
  2. `internal_owner_bound`（内部负责商务已核实绑定）
  3. `order_scope_verified`（订单/审批/范围依据可查）
  4. `payment_terms_verified`（付款/生效条件明确或列明待满足项）
  5. `target_date_verified`（明确内部需求到货日，或显式确认“进度监测”模式）
  6. `history_reviewed`（历史上下文核对范围已记录）
  7. `supplier_contact_verified`（至少一名供应商微信/IM 对接人已核实）
- **四项启动验收条件**：群订阅就绪、首轮正文顺序与内容核对通过、在线台账回写并回读一致、本地消费状态落盘完成。

---

## 4. 本地 SQLite WAL 10 表模型

`CoordinatorStore` 强制开启 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=FULL`、`PRAGMA foreign_keys=ON`：

| 表名 | 用途 | 关键一致性机制 |
| --- | --- | --- |
| `meta` | 全局元信息与 schema 版本 | 主键幂等读写 |
| `applications` | 申请主状态、输入哈希、版本、摘要指纹、七项就绪 JSON、确认回执 | 乐观版本 + `input_hash` 变更检测 |
| `application_history` | 全量状态与字段变更审计流水 | 只追加（Append-only） |
| `message_routes` | 内部出站/摘要消息 ID 与申请的路由映射 | `message_id` 主键 |
| `inbox` | 不可变收件索引与歧义候选列表 | `message_id` 幂等去重 |
| `tasks` | 带租约（`lease_token`/`lease_until`）与指数退避重试的持久化任务队列 | `dedup_key` 唯一约束 |
| `dual_actions` | 跨端受控动作租约与回执 | `lease_epoch` 校验 |
| `outbox` | 内部受控发件箱（`pending -> leased -> submitting -> uncertain \| sent`） | 跨边界标记防重发 |
| `groups` | 白名单外部群登记 | `(source, exact_name)` 唯一 |
| `daily_digests` | 每日汇总防重与补发水位 | `digest_date` 主键 |

---

## 5. 关键工程韧性设计

### 5.1 供应商消息审批与未知结果熔断

```mermaid
sequenceDiagram
  participant Engine as 协调引擎
  participant Gate as 审批指纹门 (无发送权)
  participant Owner as 负责人 (内部机器人)
  participant GW as 外部 IM 网关

  Engine->>Gate: 提交拟发草稿 + 范围 + 附件哈希
  Gate-->>Engine: 生成绑定 SHA-256 指纹的待批项
  Engine->>Owner: 展示四段背景 + 完整原话 + 对象/@ 策略
  Owner->>Engine: 逐条明确批准 (绑定精确指纹)
  Engine->>GW: 临发前实时拉取群最新消息
  alt 依据未变且指纹有效
    Engine->>Engine: 持久化跨边界占位标记 (sending)
    Engine->>GW: 调用受控发送接口
    alt 发送返回明确成功
      Engine->>GW: 严格群内回读核验我方正文
      Engine->>Owner: 回报 verified_sent
    else 超时 / 异常 / 结果未知
      Engine->>Engine: 熔断置为 uncertain (严禁自动重发)
      Engine->>Owner: 告警需核对，不重发
    end
  else 临发前群内已有新实质进展或正文变更
    Engine->>Engine: 自动中止并重评，旧批准失效
  end
```

### 5.2 全局 FIFO 共享读取槽与同群多批次扇出

- 当多个供应商群共享有限的远端读取资源时，`SharedReadSlot` 使用目录锁 + 持久化 `slot.json` 维护 FIFO 排队顺序；只有拿到终态完成或经原件核实失败的回执后才释放读取槽，防止本地进程崩溃导致误释放正在远端执行的任务。
- 同一群挂载多个采购批次时，`GroupFanoutWorker` 仅执行一次群级读取，随后将不可变消息窗口扇出到各独立批次，每批次拥有独立的去重键（含 `batch_id`）、消费游标与台账回读结果，单批异常不阻塞同群其他批次。

### 5.3 持续阻塞分级与业务导向汇报

- **持续阻塞升级**：读取失败、事件积压或有效检查点逾期持续 `2h` 进入 Level 1 系统修复升级，持续 `24h` 进入 Level 2 外部依赖协调；结合 `30m` 补查合同、`75m` 宽限与 `5m` 稳定观察检测静默停摆。
- **五项恢复真实验收**：晨报或恢复通知声称“群跟踪恢复”时，必须同时满足 `read`、`analyze`、`ledger_write`、`readback`、`consume` 五项均为 `True`，否则只能报 `business_blocker`。
- **技术内务静默**：代码修复、日志优化、单测增补等记为 `kind="technical"` 留存后台，绝不向业务负责人发送无业务价值的“系统正常”占位晨报。
