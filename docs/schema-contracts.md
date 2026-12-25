# JSON Schema 契约与台账字段规范

所有 LLM 结构化分析环节均通过 `schemas/*.schema.json` 进行强约束校验（`additionalProperties: false`），并由 `src/pfa/adapters/llm/base.py` 中的纯标准库校验器执行 Fail-Closed 校验。

## 1. 九份 LLM 输出契约

| Schema 文件 | 使用阶段 | 核心输出字段 | 关键安全约束 |
| --- | --- | --- | --- |
| `group_analysis.schema.json` | 外部群新消息业务分析 | `summary`, `business_changed`, `risk_level`, `risk_reason`, `supplier_ship_date`, `supplier_arrival_date`, `plan_certainty`, `followup_draft` | `plan_certainty` 强制区分 `unconfirmed / estimated / committed / conditional` |
| `handoff_analysis.schema.json` | 采购商务内部交接提取 | `summary`, `facts[]`, `missing_items`, `followup_draft`, `needs_user_decision`, `attachment_pending` | 提取事实的 `certainty` 固定为 `internal_report_unverified`，禁止直接升格为已核实供应商承诺 |
| `owner_dialogue_analysis.schema.json` | 负责人自然对话统一理解 | `reply`, `actions[]`, `context_requests[]`, `clarification_scope_ids`, `resolved_clarifications` | 动作枚举仅限内部协调动作，不含供应商发送指令 |
| `rd_receipt_context.schema.json` | 研发多批收货答复归属 | `decisions[{record_id, received_all, issue, quote, certainty}]`, `needs_clarification` | 区分 `issue: none / reported / unknown`，模糊回复触发 `needs_clarification=true` |
| `supplier_initial_review.schema.json` | 供应商初次跟进规划与复核 | `decision (draft/wait/blocked)`, `text`, `reason`, `user_summary`, `next_check_at` | 决定 `wait` 时自动持久化下一检查点，不强行拟稿 |
| `supplier_feedback_preflight.schema.json` | 源群暂不可读时的负责人反馈预判 | `kind`, `selected_candidate_id`, `needs_latest`, `reply`, `edit_instructions`, `rule_requests` | 先落实规则/措辞反馈并及时回复，避免静默等待 |
| `supplier_feedback_analysis.schema.json` | 负责人对草稿修改/提问的完整理解 | `intent`, `selected_candidate_id`, `revised_text`, `assessment` | 明确修改意图的输出仍需独立事实复核并重新绑定批准 |
| `supplier_feedback_review.schema.json` | 新版草稿独立事实复核 | `approved`, `final_text`, `reason`, `user_reply` | 仅代表事实复核通过，不构成人工外发批准 |
| `supplier_dispatch_review.schema.json` | 获批后临发前上下文复核 | `decision (send_approved / no_longer_needed / needs_revision / uncertain)` | 若群内已有新进展导致原稿过时，立即熔断返回 `needs_revision` 或 `no_longer_needed` |

## 2. 在线四表关联模型（`LedgerAdapter`）

通过 `config.example.json` 中的 `adapters.ledger.field_map` 支持自定义任意中英文字段名，默认四表语义如下：

1. **接手申请表（`intake`）**：记录提交入口、目标群、负责商务、研发需求人列表、跟进范围、目标到货日、交接摘要及版本、待补项与受理状态。
2. **交付主表（`main`）**：按“供应商 + 物料/版本 + 交付批次”建行，分别维护应交/已发/实收/合格数量、内部需求日、供应商发货/到货计划与确定度、当前阶段、风险与下一检查点。
3. **群与联系人目录（`contacts`）**：记录精确群名、外部昵称、真实姓名、职责与身份核实状态；群级监控配置一份复用，避免同群多料重复轮询。
4. **跟进明细表（`details`）**：以外部事件编号为去重键，记录有业务意义的群回复、内部交接转述、审批提案、发送回执与研发收货/异常结果。
