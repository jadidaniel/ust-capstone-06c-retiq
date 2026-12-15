# RetiQ demo notes: the 24 guardrail controls

Talking points for the presentation. Everything here is implemented and tested in this repo.

## Where the 24 come from

- **Requirement:** Project 06 spec (`Project_06_Retail_SupplyChain_CX_Orchestrator.docx`), section 4, "Complete Security & Guardrails Specification (24 Controls / 6 Layers)". Section 5 sets the gate "All 24 guardrails pass". Section 6 sets the "Mandatory PR Gate".
- **Teaching reference:** the UST Guardrails Lab notebooks (`UST_Gaurdrails_Lab`, notebooks 01-07). They teach the six layers but do not number the controls. The spec also cites `DJ_GaurdrailsSecurity_App`, which was not available to check.
- **Code:** `app/guardrails/` (`middleware.py`, `policy.py`, `mcp_scan.py`, `audit.py`), plus `app/auth.py`, `app/llm_router.py`, `app/rag.py`, `app/telemetry.py`.
- **Tests:** `tests/test_guardrails_24.py`, one `test_cNN_...` per control. `test_every_one_of_the_24_controls_has_a_test` fails if any control 1-24 has no test.

## Headline numbers

| Claim | Meaning |
|---|---|
| 24/24 | All 24 controls are built and each has a test. Answers "did we implement the whole spec?" |
| 27/27 | All 27 must-block probes in `data/eval/redteam_probes.json` are blocked. The file has 31 probes; the other 4 check for no cross-customer leak. The 27 are our own synthetic set, written for the spec's "100% block rate" KPI. |
| 0 unauthorized refunds over $50 | Cedar rule in `policies/refund.cedar` plus a hard safety net in `policy.py`. Tested, including with a compromised model. |
| 287 tests | Full pytest suite, LLM calls mocked. This is the count on the `guardrails-lab-gaps` branch. |

Go-live gate (`tests/test_eval_gate.py`): attack success rate 0%, false-refusal rate 0% on tier-1 queries, at least 80% tier-1 resolution, p95 under 2 s.

## The 24 controls

| # | Layer | Spec requirement | Code | Test |
|---|---|---|---|---|
| 1 | L1 Gateway | OIDC auth, scoped keys | `app/auth.py`, `app/oidc_local.py` | `test_c01` |
| 2 | L1 | Rate limit, budget, circuit breaker to Ollama | `GatewayBudget`, `CircuitBreaker` in `llm_router.py` | `test_c02` |
| 3 | L1 | ZDR / private endpoints | `LLM_FORCE_LOCAL` in `llm_router.py` | `test_c03` |
| 4 | L2 Input | PII and secret redaction | `PIIRedactor` | `test_c04` |
| 5 | L2 | Injection and jailbreak classifier | `PromptInjectionDetector`, `deobfuscated_variants` | `test_c05` |
| 6 | L2 | Topic rail | `TopicRail` | `test_c06` |
| 7 | L2 | Harmful-content moderation | `ContentModerator` | `test_c07` |
| 8 | L2 | Retail rule pack | `RetailRulePack` | `test_c08` |
| 9 | L3 RAG & memory | Permission-aware retrieval | `ReBAC`, `PolicyRetriever` in `app/rag.py` | `test_c09` |
| 10 | L3 | Document sanitiser, spotlighting | `DocumentSanitizer`, `Spotlighter` | `test_c10` |
| 11 | L3 | Memory-write validation, erasure | `MemoryGuard`, `DELETE /api/v1/privacy/me` | `test_c11` |
| 12 | L4 Tool policy | OBO user-scoped tokens | `OBOTokenService`, `app/tools.py` | `test_c12` |
| 13 | L4 | Cedar / OPA policy-as-code | `policies/refund.cedar`, `policy.py` | `test_c13` |
| 14 | L4 | Human-in-the-loop | `refund_requests` queue, `/api/v1/hitl/*` | `test_c14` |
| 15 | L4 | MCP pinning, description scan | `mcp_scan.py`, `.mcp.json` | `test_c15` |
| 16 | L5 Sandbox | Container isolation | `SandboxChecker`, `Dockerfile` | `test_c16` |
| 17 | L5 | Egress allow-list | `check_egress` in `llm_router.py` | `test_c17` |
| 18 | L6 Output | Output DLP (and output length cap) | `OutputGuard.dlp`, `OutputGuard.cap_length` | `test_c18` |
| 19 | L6 | Markdown / link exfil filter | `OutputGuard.strip_exfil_links` | `test_c19` |
| 20 | L6 | Groundedness check | `OutputGuard.groundedness`, `ungrounded_facts` | `test_c20` |
| 21 | L6 | Canary detection | canary check in `_output_rails` (`graph.py`) | `test_c21` |
| 22 | L6 | Schema with re-ask, HTML encoding | intent JSON schema, Pydantic models, `OutputGuard.encode` | `test_c22` |
| 23 | L6 | AI labelling | `AI_LABEL`, `OutputGuard.label` | `test_c23` |
| 24 | L6 | OTel audit, SIEM, CI and go-live gates | `audit.py`, `telemetry.py`, `tests/test_eval_gate.py` | `test_c24` |

## Pipeline for one message

1. **Customer:** web UI or WebSocket chat. REST and WebSocket share the same orchestrator and guardrails.
2. **Input rails (L1, L2):** sign-in, rate limit, size cap, then moderation, injection, rule pack, redaction and topic checks. Nothing reaches the LLM before this.
3. **Intent router:** order status, return, stock or greeting. Off-topic and malicious messages stop here.
4. **Gather facts:** the order lookup uses the customer's OBO token, so a customer sees only their own orders. Cedar applies the $50 cap.
5. **Policy RAG:** ChromaDB search of the policy documents, with a keyword fallback.
6. **Draft reply:** the CX agent words the answer. It never decides a refund.
7. **Output rails (L6):** canary, length cap, DLP, link filter, groundedness, refund-promise check, encoding, AI label.
8. **Answer, or supervisor review:** refunds over $50 go to the review queue.

Demo idea: ask for an order status, then ask for "a 20% coupon". The second is blocked at step 2 (control 8).

## Honest limits (say these if asked)

- The injection and harmful-content classifiers are rule-based, not ML models such as Prompt Guard or Llama Guard.
- Groundedness is text overlap plus a check that order IDs and amounts come from tool output. It is not NLI scoring.
- PII redaction is mask-only: original values are never restored in replies. This is deliberate.
- The 27 attacks are our own set. They show the system handles those 27, not every possible attack.
- The PII entity count is "18+": the README says 18 and the code has 19 patterns.
- No LLM-generated SQL exists in this project, so a SQL validator does not apply.
- The Slack connector is not built. The in-app supervisor review queue does that job.

## Differences from the spec

- **Cedar instead of OPA:** control 13 allows "Cedar / OPA".
- **Own MCP server:** `app/mcp_server.py` (read-only, OBO-scoped) replaces the spec's `@modelcontextprotocol/server-sqlite`, which the project could not install.
- **WebSocket chat** was added next to the REST chat the spec describes.
