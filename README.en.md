# Procurement Fulfillment Agent (PFA)

> **A zero-dependency, fail-closed, human-in-the-loop (HITL) orchestration engine for AI-assisted procurement fulfillment and supplier delivery tracking.**

[中文 README](README.md) | [Architecture (ZH)](docs/architecture.md) | [Fulfillment Rules (ZH)](docs/fulfillment-rules.md) | [Schema Contracts](docs/schema-contracts.md) | [Adapters & Deployment](docs/adapters-and-deployment.md) | [Security Policy](SECURITY.md)

---

## Overview

Tracking hardware and manufacturing deliveries across supplier chat groups, online ledgers, and internal R&D teams is error-prone when handed directly to autonomous LLM agents. **Procurement Fulfillment Agent** turns production lessons into a deterministic, auditable workflow engine:

- **Zero Third-Party Core Runtime Dependencies**:
  - Core orchestrator, SQLite WAL state machine, cryptographic approval gate, bounded OCR window alignment, pure-stdlib PNG pixel decoder, and test suite run on **Python 3.10+ standard library only**.
  - Persistent unread-event listener and daemon supervisor run on **Node.js 22+ native ESM only** (no `node_modules`, no Redis/Celery).
- **6-Stage End-to-End Lifecycle**:
  1. **Intake & Authorization**: Discovers new tracking requests from a 4-table ledger using immutable record keys and trusted system submitter identities.
  2. **Internal Handoff & 7-Point Readiness Gate**: Routes multi-order buyer dialogues cleanly (holding ambiguous replies for numbered clarification), requires explicit versioned summary confirmation (plain "OK" never activates tracking), and enforces 7 deterministic readiness checks that LLMs cannot self-populate.
  3. **External Group Collection, Bounded Alignment & Fan-out**: Combines WebSocket push + 30-minute fallback polling, a cross-group FIFO shared read slot, strictly bounded display-only OCR tolerance (protecting numbers, dates, units, negations, and speakers), and single-read multi-batch fan-out.
  4. **Isolated LLM Reasoning & Cryptographic Approval Gate**: Runs stateless, tool-free LLM calls validated against 9 strict JSON Schemas. Every outbound supplier message binds its SHA-256 text hash, group, verified contact, `@` mention policy, attachment hashes, and scope version; pre-send live re-verification + an **unknown-result fuse** strictly prevent duplicate supplier messages.
  5. **Post-Shipment R&D Receipt Closeout**: Stops chasing the supplier once full shipment/carrier sign-off is verified, initiates scoped internal receipt confirmation with authorized R&D requesters during business hours, and resolves contextual multi-batch replies without conflating carrier sign-off, receipt, warehousing, QC, or payment.
  6. **Escalation & Business-First Reporting**: 2h/24h tiered blocking escalation, silent-stall detection (30m contract / 75m grace / 5m steady check), 5-point verified recovery proof, 21:00 concise 4-part daily briefs, and 09:30 business-only morning reports (technical housekeeping never spams owners).

---

## Quick Start (Zero-Config Mock E2E Demo)

Requirements: **Python 3.10+** (and optionally **Node.js 22+** for the ESM listener test suite).

```bash
# 1. Run the full 6-stage simulated workflow with fictional suppliers & orders
PYTHONPATH=src python3 examples/mock_e2e_demo.py

# 2. Run the full offline Python unit test suite
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 3. Run the Node.js ESM listener & event-store tests
node --test tests/js/*.test.mjs

# 4. Run the automated desensitization & leak audit
python3 scripts/desensitize_audit.py
```

---

## Pluggable Adapters

All external integrations are decoupled behind three interfaces (`src/pfa/adapters/`):

- **`LLMProvider`**: Ships with `MockLLMProvider`, `OpenAICompatibleProvider` (stdlib `urllib`, works with OpenAI, OpenAI-compatible Gemini/Claude gateways, Ollama, vLLM), and `IsolatedCLIProvider` (tool-free subprocess isolation).
- **`LedgerAdapter`**: Ships with `InMemoryLedgerAdapter` and `FeishuLarkCLIAdapter` (configurable field-name mapping across 4 tables: `intake`, `main`, `contacts`, `details`).
- **`IMGatewayAdapter`**: Ships with `MockIMGatewayAdapter` (supports unread pushes, OCR jitter injection, and send-timeout fault simulation) and `RemoteHTTPGatewayAdapter` (generic WebSocket + async HTTP polling contract).

---

## Security & Compliance

- **No reverse engineering or unauthorized client hooks** are included in this repository. External messaging relies purely on pluggable compliant gateway contracts.
- **Human approval is mandatory by default** for every supplier-facing message, and **unknown send outcomes never auto-retry**. See [SECURITY.md](SECURITY.md) for the full threat model and invariants.

## License

Licensed under the [Apache License 2.0](LICENSE).
