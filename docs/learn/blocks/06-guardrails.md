# Block 6 — Safety and trust guardrails

**Files:** `backend/app/services/rag/guardrails/` — `guard.py`, `injection.py`, `pii.py`,
`moderation.py`, `grounding.py`, `normalize.py`, `judge.py`; the stages in `rag/stages.py` ·
**Tests:** `tests/test_guardrails.py`, `tests/test_guardrails_wiring.py`

## The problem it solves

A RAG system reads documents that other people wrote, and then talks to your user. That opens four
gaps: a document can contain instructions ("ignore your rules and…") that the model follows; personal
data in a document can end up at a model vendor and on a screen; the answer can be something you must
not publish; and `[Source 3]` can point at nothing, or at a passage that says something else.

## The ports

| Port | Method | Shipped adapter |
|---|---|---|
| Injection screener | `screen(text) -> [(rule, start, end)]` | `HeuristicInjectionScreener` (offline) |
| Model screener | `screen(passages) -> [bool]` | `LLMInjectionScreener` |
| PII detector | `find(text, types) -> [(type, start, end)]` | `RegexPIIDetector` (offline) |
| Moderator | `moderate(text) -> (flagged, categories)` | `LLMModerator` |
| Grounding judge | `unsupported(claims, sources) -> [claim]` | `LLMGroundingJudge` |

`Guard` (in `guard.py`) is the composition: one per request, it reads the settings and request flags,
calls the adapters and builds the report.

## Where it runs

```
retrieve → business_rerank → graph → input_guard → compression → … → generate
                                     ▲ injection screening + PII redaction
answer → moderation → pii_redaction → grounding → citations
```

- Chunk content, section titles and graph facts are all screened.
- Multi-hop sends chunk text to a model between hops, so it screens there too.
- The pipeline screens once more after the last stage, so a custom stage list that leaves the guard
  out, or adds chunks after it, is still covered. Screening the same text twice costs nothing.
- Custom `output_stages` run before the built-in guards; they can't drop them. A stage with a
  built-in's name replaces it.
- Agents: retrieval and web results are screened before they are cut to length; thoughts, tool inputs
  and tool results are PII-redacted; the final answer (also the one returned at max steps) is
  moderated and redacted. Sub-agents share the parent's guard. Agents have no per-request flags and no
  citation check; the deployment settings apply.

## What's covered

**Prompt injection** (`GUARDRAIL_INJECTION=off|heuristic|llm`, default `heuristic`). Named rules:
instruction override, role reassignment, text addressed to an AI, system-prompt exfiltration, fake
chat markers, exfiltration through URLs or markdown images, tool-call steering, concealment. A rule
needs an instruction aimed at an assistant, so "please ignore the previous invoice" or an article
quoting an attack passes. Matching runs on a normalized copy, so line wraps, zero-width characters and
hidden Unicode tag text don't help an attacker. `GUARDRAIL_INJECTION_ACTION=remove` (default) cuts the
sentence and leaves `[removed: possible embedded instruction]`; `flag` only reports. `llm` adds one
batched helper-model call for paraphrases; a passage only that call flags is dropped whole, and if the
call fails the heuristic result stands and `injection_llm` appears in `degraded`.

**PII** (`GUARDRAIL_PII=off|redact`, or `"redact_pii": true`). Email, phone, credit card (Luhn), US
SSN, Canadian SIN (Luhn, written in groups), IBAN (mod 97), replaced with `[EMAIL]` and so on.
`GUARDRAIL_PII_TYPES` narrows the list.

**Moderation** (`GUARDRAIL_MODERATION=off|llm`, or `"moderate": true`). A flagged answer is replaced by
a fixed neutral message. It **fails closed**: an error or an unreadable verdict also withholds the
answer. The request still succeeds, so the tokens are metered.

**Grounding.** Citation numbers that don't exist are always reported (`invalid_citations`), free.
`GUARDRAIL_GROUNDING=llm` (or `"verify_grounding": true`) adds one judge call that lists cited claims
their sources don't support. It reports only; the answer is never edited.

A request flag can only switch a check **on**.

## The report

`safety` on the response, on the stream's `done` event and on the agent response:

```json
{"injection": {"action": "remove", "rules": ["instruction_override"], "chunk_ids": ["…"]},
 "pii": {"retrieved": {"email": 2}, "output": {"phone": 1}},
 "moderation": {"flagged": true, "categories": ["harassment"]},
 "grounding": {"invalid_citations": [7], "claims_checked": 3, "unsupported_claims": ["…"]}}
```

It is `null` when there is nothing to report. It holds rule names, ids, counts and categories, never
the matched text or the PII values (`unsupported_claims` quotes the answer the user already got).

## Cost and streaming

The offline checks are free. The `llm` options call `DEFAULT_FAST_MODEL`; like the evaluator and the
compressor, those helper calls are **not** written to the usage record, so price them into your plans.

With moderation or PII redaction on, a streamed answer can't be checked token by token, so it is
buffered and sent as one `token` event: the first token arrives when the whole answer is ready.

## Honest limits

- The heuristics miss paraphrases, other languages, look-alike letters from other alphabets, attacks
  split across chunks or between a title and its text, and instructions quoted mid-sentence. They can
  also cut a harmless sentence. Treat them as one layer, next to the system prompt and narrow tool
  permissions.
- The model screener, moderator and judge read untrusted text and can themselves be talked round.
- PII redaction does **not** find names or postal addresses, nor numbers written in unusual ways (a
  phone or SIN with no separators).
- The user's own question and the stored conversation history are **not** redacted or screened.
- Your embedding and reranker vendors still see raw text: the query, and the chunks. Stored documents
  are unchanged.
- File names shown in citations are not redacted.
- Agent thoughts are PII-redacted but not moderated, and in a stream they are sent as they happen.

## Recipe — a client's adapter

Names and addresses need an NER model such as Microsoft Presidio. Implement the port, keep the regex
types, and swap it in at startup:

```python
class PresidioDetector(RegexPIIDetector):
    def find(self, text, types):
        names = [("person", r.start, r.end) for r in analyzer.analyze(text, language="en", entities=["PERSON"])]
        return super().find(text, types) + names

Guard.detector = PresidioDetector()   # pipeline and agents
```

`Guard.moderator` (a vendor moderation API), `Guard.screener`, `Guard.llm_screener` and `Guard.judge`
swap the same way.

## Vocabulary

*prompt injection (indirect), data exfiltration, PII redaction, fail-closed, grounding, faithfulness.*
