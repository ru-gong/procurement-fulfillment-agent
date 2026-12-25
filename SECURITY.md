# Security & Compliance Policy

## Core Security Invariants

`procurement-fulfillment-agent` is designed around fail-closed, human-in-the-loop (HITL) procurement operations:

1. **No Unapproved Outbound Supplier Messages**
   - Listeners, ledger sync workers, and LLM analyzers do not hold supplier-sending capability.
   - Every outbound supplier message (including short polite acknowledgements) must pass independent factual review and carry a durable human approval bound to the SHA-256 fingerprint of the exact text, target group, verified contact, `@` mention policy, attachment hashes, and scope version.
   - Any change to text, target, contact, mention policy, or attachments invalidates the approval immediately.

2. **Prompt Injection Isolation (Data vs. Control Plane)**
   - External group messages, internal chat messages, ledger cells, and attachment snippets are strictly untrusted data.
   - LLM execution runs in a stateless, tool-free boundary returning JSON validated against strict schemas (`schemas/*.schema.json`).
   - Chat content or model output can never modify credentials, switch bot/app identities, relax approval gates, write protected business fields (order quantity, required arrival date, payment status, technical approval), or grant authorization.

3. **Unknown-Result Fuse (Zero Duplicate Send)**
   - Before crossing any external send boundary, a persistent claim marker is flushed to disk.
   - If network timeouts or process crashes leave a send outcome uncertain, the engine halts in `uncertain` and requires readback verification—never automatically retrying an unverified outbound send.

4. **Strict Local File & Secret Hygiene**
   - Private runtime directories enforce `0700` permissions; state files, SQLite databases, and API key files enforce `0600` permissions and owner matching.
   - Symlinks along runtime, database, or credential paths are rejected fail-closed.
   - API keys are never passed into LLM subprocess environments, logs, ledgers, or chat summaries.

5. **Third-Party IM Compliance Boundary**
   - This repository **does not include** any reverse-engineering code, client memory/database decryption, or unauthorized automation for any third-party messaging app.
   - External messaging is abstracted behind `IMGatewayAdapter` (with a local mock simulator and a generic Webhook/WebSocket HTTP adapter contract). Operators are solely responsible for connecting compliant official APIs or authorized enterprise messaging gateways.

## Reporting a Vulnerability

Please do not open public issues for security vulnerabilities. Report privately via repository security advisories with reproduction steps and affected module names.
