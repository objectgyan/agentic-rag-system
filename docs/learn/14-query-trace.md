# 13 · A query, traced end-to-end

One real question, followed through every layer of the system, naming the technology at each hop.
This is the page that turns the [glossary](13-rag-glossary.md) from words into a mental movie — the
thing you replay in your head when a customer asks "so how does it actually work?"

We'll trace the exact query used to smoke-test the [evaluation harness](15-evaluation.md):

> **"Who led the Apollo internal project?"** → *"The Apollo internal project was led by engineer
> Maria Chen [Source 1]."*

```mermaid
flowchart TB
    REQ["POST /api/v1/query<br/>{ question, conversation_id? }"] --> MW["Middleware:<br/>decode JWT → tenant_id"]
    MW --> DEP["Dependency get_current_user:<br/>SET app.current_tenant (RLS)"]
    DEP --> HIST["Load conversation history<br/>(if conversation_id)"]
    HIST --> POL["assert_model_allowed:<br/>tier may use this model?"]
    POL --> PIPE["RAGPipeline.query()<br/>runs its stages"]
    PIPE --> ENH{"Stages: route?<br/>HyDE / multi-query?"}
    ENH --> RET["HybridRetriever.retrieve()"]
    RET --> DENSE["Dense: embed query →<br/>pgvector cosine top-15"]
    RET --> SPARSE["Sparse: Postgres FTS<br/>(ts_rank)"]
    DENSE --> RRF["RRF fusion"]
    SPARSE --> RRF
    RRF --> RR["Rerank (cross-encoder)<br/>→ top-5"]
    RR --> GEN["GenerationService.generate()<br/>LLM writes answer w/ [Source N]"]
    GEN --> CITE["Keep only cited sources"]
    CITE --> USAGE["Record UsageRecord<br/>(tokens + cost)"]
    USAGE --> RESP["Response: answer + citations"]
```

Let's walk it.

## 0. The request

A `POST /api/v1/query` arrives with `{"question": "Who led the Apollo internal project?"}` and a
`Bearer` token (or `X-API-Key`). → route in `app/api/v1/query.py`.

## 1. Middleware stamps the tenant

`TenantContextMiddleware` decodes the JWT and stamps `request.state.tenant_id` / `tenant_tier` /
`user_id`. `RateLimitMiddleware` reads the tier and applies a Redis sliding-window limit. **Important:
middleware sets state but does *not* authenticate** — it's a hint, not a gate.

**Vocabulary:** *JWT, tenant, tier, rate limit.*

## 2. The dependency sets RLS context (the real gate)

The `get_current_user` dependency re-validates the token, loads the `User`, and calls
`set_tenant_context`, which runs `SELECT set_config('app.current_tenant', '<uuid>', true)` (transaction-local,
re-applied at the start of each transaction — see [04](04-multitenancy-and-rls.md)). From
here on, **every SQL query is automatically scoped to this tenant by Postgres Row-Level Security** —
the app literally cannot read another tenant's `chunks`. This is why any data route *must* depend on
`get_current_user`: without it, RLS context is never set.

**Vocabulary:** *RLS, tenant isolation, trust boundary.* *This is the box a security-minded customer
will poke hardest — be able to explain it cold.*

## 3. Conversation history (memory)

If the request carries a `conversation_id`, `_load_conversation_history` authorizes it (tenant + user)
and loads prior turns chronologically. Before generation, `ConversationMemory` (`conversation_memory.py`)
**bounds** that history: it keeps the most recent messages verbatim within a token budget and distils
older turns into a running summary — so a long chat can't blow the context window (roadmap item ②).

**Vocabulary:** *conversation memory, context window.*

Before any model work, `assert_model_allowed` checks that the tenant's tier may use the requested
`model` (free tier: the cheap models only) — a 403 here, not a surprise bill later.

## 4. Into the pipeline — the stages

`RAGPipeline.query()` runs an ordered list of **stages** (`stages.py`): route → HyDE → retrieve →
business re-rank → graph → input guard → compression → conversation memory. Each checks whether its option is on;
optional ones **degrade gracefully** (a failed LLM call is logged into a `degraded` list, not fatal).
The streaming endpoint runs exactly the same stages. (Design: [Building Block 2](blocks/02-pipeline-stages.md).)

For our simple question, enhancement is off. Had we set `use_hyde=true`, the query would first be
rewritten into a hypothetical answer passage (see [HyDE](13-rag-glossary.md#6-query-understanding))
and *that* embedded instead.

**Vocabulary:** *query enhancement, HyDE, multi-query, graceful degradation.*

## 5. Hybrid retrieval — the core

`HybridRetriever.retrieve()` runs two searches (dense then sparse) and fuses them:

**5a. Dense search.** The query is embedded (`EmbeddingService.embed_query` → OpenAI
`text-embedding-3-small` → a 1536-dim vector), then pgvector finds the nearest chunk vectors by
**cosine distance**:
```sql
SELECT ..., 1 - (c.embedding <=> :query_vec::vector) AS score
FROM chunks c
WHERE c.tenant_id = :tenant_id AND c.embedding IS NOT NULL
ORDER BY c.embedding <=> :query_vec::vector
LIMIT 15                     -- top_k * 3 candidates
```
This finds chunks about *"Maria Chen led Apollo"* even if the query said "who ran the project."

**5b. Sparse search (keyword).** In parallel, Postgres full-text search ranks chunks by keyword
relevance — `ts_rank` over the GIN-indexed `content_tsv` column (migration 006) — catching exact
tokens like a project code that embeddings blur. This runs **in the database**; it replaced an
earlier in-Python BM25 that loaded ≤1000 rows per query (roadmap item ⑤).

**5c. RRF fusion.** The two ranked lists are merged with **Reciprocal Rank Fusion**: each chunk gets
`Σ weight/(k + rank)`, so anything ranked highly by *either* search rises. No score-scale juggling.

**Vocabulary:** *dense/semantic search, embedding, cosine, pgvector, sparse/BM25, hybrid, RRF, top-k.*

## 6. Reranking

The fused shortlist goes to `_rerank`. With a **cross-encoder** configured (Cohere or a local
sentence-transformers model), it scores each `(query, chunk)` **pair jointly** and reorders — far
sharper than the vector similarity from step 5. In our local run no reranker was configured, so this
is a no-op that just keeps the top-5. Best-effort: any failure falls back to the fused order.

**Vocabulary:** *reranking, cross-encoder vs bi-encoder, top-k cutoff.* (Deep dive:
[`../RERANKING.md`](../RERANKING.md).)

## 7. Generation

`GenerationService.generate()` assembles the prompt —
```
System: Answer from the context. Cite sources as [Source N].
Context:
[Source 1] The Apollo internal project was led by engineer Maria Chen who designed the core system...
[Source 2] ...
Question: Who led the Apollo internal project?
```
— and calls the LLM through the **LLM port** (`get_llm(model)` → the Anthropic, OpenAI, or
OpenAI-compatible adapter; see [Building Block 1](blocks/01-llm-provider.md)). Here the model was
`gpt-4o-mini` with a low temperature hint (Claude models ignore sampling parameters; grounding comes
from the prompt). The model writes: *"The Apollo internal project was led by engineer Maria Chen
[Source 1]."*

**Vocabulary:** *prompt, system prompt, grounding, temperature, provider routing.*

## 8. Citation filtering

`_extract_cited_sources` parses the answer for `[Source N]` markers and returns **only the sources the
answer actually cited** (here, Source 1) — enriched with document names in a single lookup. So the
"Sources" list reflects what *truly grounded* the answer, not everything retrieved.

**Vocabulary:** *citation, grounding, hallucination (its absence).*

## 9. Usage + response

A `UsageRecord` is written (tokens, model, estimated cost, period) for billing/limits, and the
response returns the answer, the filtered citations, `retrieval_time_ms`, and the `degraded` list.
With `trace=true` it also returns the trace: one span per stage (`stage.retrieve`, …), plus
`retrieve` and `generate`, chunk scores, tokens and cost. Done.

**Vocabulary:** *usage metering, tokens.*

---

## The same trace, as a sentence you can say out loud

> "A query comes in, we decode the JWT and set the Postgres RLS tenant context so everything's
> isolated, and check the tenant may use the requested model. The pipeline runs its stages — optionally
> rewriting the query with HyDE — then does **hybrid retrieval** —
> dense pgvector search for meaning plus Postgres full-text search for keywords, fused with RRF. A **cross-encoder
> reranker** sharpens the top results, the LLM writes a grounded answer citing `[Source N]`, and we
> return only the sources it actually cited. Every hop degrades gracefully and we meter usage per
> tenant."

If you can say that unprompted, you can hold your own in the room.

---

Prev: [The RAG glossary](13-rag-glossary.md) · Next: [Measuring quality (evaluation) →](15-evaluation.md)
