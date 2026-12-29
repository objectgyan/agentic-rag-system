"""Pipeline stages — the RAG query path as a list of small, swappable building blocks.

Before this module, ``RAGPipeline.query`` was one long function driven by 18 boolean flags, and
the streaming path was a separate, thinner copy that silently skipped most features. Now every
step is a ``Stage``; the pipeline runs the same list for blocking and streaming queries.

A stage is three things:

- ``name`` — also the label recorded in ``ctx.degraded`` when an optional stage fails;
- ``applies(ctx)`` — whether it should run for this request (usually: is its option on?);
- ``run(ctx)`` — mutate the shared ``QueryContext`` (rewrite the query, set/replace chunks, ...).

Output stages (``OUTPUT_STAGES``) are the same kind of object, run after generation over
``ctx.answer``; a ``fail_soft = False`` output stage that raises withholds the answer.

``fail_soft = True`` marks a stage as an *optional accelerator*: if it raises, the pipeline logs
it, records the name in ``ctx.degraded`` and carries on with what it has (F12). Retrieval itself
is not fail-soft — without it there is nothing to answer from.

To customize for a client, build your own list (insert a PII filter, an ACL filter, a domain
re-ranker, ...) and pass it as ``RAGPipeline(..., stages=[...])``. See
docs/learn/blocks/02-pipeline-stages.md.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Protocol, Sequence

from app.services.rag.guardrails import WITHHELD_MESSAGE, Guard
from app.services.rag.retriever import RetrievedChunk
from app.services.rag.tracing import QueryTrace

if TYPE_CHECKING:  # pragma: no cover
    from app.services.rag.pipeline import RAGPipeline

logger = logging.getLogger(__name__)


@dataclass
class QueryOptions:
    """Every per-request knob of the query API, in one place."""

    collection_ids: Optional[List[str]] = None
    top_k: int = 5
    model: Optional[str] = None
    use_reranking: bool = True
    use_hyde: bool = False
    use_multi_query: bool = False
    temperature: float = 0.1
    include_citations: bool = True
    evaluate: bool = False
    use_compression: bool = False
    use_multi_hop: bool = False
    max_hops: int = 2
    use_graph: bool = False
    trace: bool = False
    use_routing: bool = False
    boosts: Optional[List[dict]] = None
    # Guardrails: each can only switch a check on (deployment settings are OR-ed in by ``Guard``).
    redact_pii: bool = False
    moderate: bool = False
    verify_grounding: bool = False


@dataclass
class QueryContext:
    """The state that flows through the stages for one query."""

    query: str
    opts: QueryOptions
    pipeline: "RAGPipeline"
    search_query: str = ""
    chunks: List[RetrievedChunk] = field(default_factory=list)
    intent: Optional[str] = None
    skip_retrieval: bool = False
    hops: List[str] = field(default_factory=list)
    graph_facts: List[str] = field(default_factory=list)
    history: Optional[List[Dict[str, str]]] = None
    summary: Optional[str] = None
    degraded: List[str] = field(default_factory=list)
    trace: QueryTrace = field(default_factory=QueryTrace)
    # Set after generation; what output stages inspect and may rewrite.
    answer: str = ""
    # Free-form scratch space for custom stages.
    extras: Dict[str, Any] = field(default_factory=dict)
    guard: Guard = field(init=False)

    def __post_init__(self) -> None:
        self.search_query = self.search_query or self.query
        self.guard = Guard(
            redact_pii=self.opts.redact_pii,
            moderate=self.opts.moderate,
            verify_grounding=self.opts.verify_grounding,
            degraded=self.degraded,
        )


class Stage(Protocol):
    name: str
    fail_soft: bool

    def applies(self, ctx: QueryContext) -> bool: ...

    async def run(self, ctx: QueryContext) -> None: ...


async def run_stages(stages: Sequence[Stage], ctx: QueryContext) -> None:
    for stage in stages:
        if not stage.applies(ctx):
            continue
        try:
            # Every stage is traced automatically — custom stages included.
            with ctx.trace.span(f"stage.{stage.name}"):
                await stage.run(ctx)
        except Exception:
            if not stage.fail_soft:
                raise
            logger.warning("stage %r failed; continuing without it", stage.name, exc_info=True)
            ctx.degraded.append(stage.name)


async def run_output_stages(stages: Sequence[Stage], ctx: QueryContext) -> None:
    """Like ``run_stages`` but never raises: tokens are already spent and must still be metered, so
    a ``fail_soft = False`` stage that errors withholds the answer instead."""
    for stage in stages:
        try:
            if not stage.applies(ctx):
                continue
            with ctx.trace.span(f"stage.{stage.name}"):
                await stage.run(ctx)
        except Exception as exc:
            # Class name only: an exception message can quote the text being checked.
            logger.warning("output stage %r failed (%s)", stage.name, type(exc).__name__)
            if stage.fail_soft:
                ctx.degraded.append(stage.name)
            else:
                ctx.answer, ctx.hops = WITHHELD_MESSAGE, []
                ctx.guard.withheld_by_error(stage.name)


async def guard_context(ctx: QueryContext) -> None:
    """Screen everything document-derived in the context. Repeating it is free and counts nothing twice."""
    if ctx.guard.screens_input:
        ctx.chunks, ctx.graph_facts = await ctx.guard.context(ctx.chunks, ctx.graph_facts)


# ---------------------------------------------------------------------------------------------
# Built-in stages, in their default order.
# ---------------------------------------------------------------------------------------------


class RouteStage:
    """Intent routing (item 4): chit-chat skips retrieval and the query rewriters."""

    name = "routing"
    fail_soft = True

    def applies(self, ctx: QueryContext) -> bool:
        return ctx.opts.use_routing

    async def run(self, ctx: QueryContext) -> None:
        from app.services.rag.intent import IntentClassifier

        ctx.intent = (await IntentClassifier().classify(ctx.query)).intent
        if ctx.intent == "chitchat":
            ctx.skip_retrieval = True


class HydeStage:
    """HyDE: search with a hypothetical answer instead of the question."""

    name = "hyde"
    fail_soft = True

    def applies(self, ctx: QueryContext) -> bool:
        return ctx.opts.use_hyde and not ctx.skip_retrieval

    async def run(self, ctx: QueryContext) -> None:
        ctx.search_query = await ctx.pipeline.query_enhancer.hyde_generate(ctx.query)


class RetrieveStage:
    """Fetch candidate chunks: multi-query fan-out, multi-hop, or a single hybrid search."""

    name = "retrieve"
    fail_soft = False

    def applies(self, ctx: QueryContext) -> bool:
        return not ctx.skip_retrieval

    async def run(self, ctx: QueryContext) -> None:
        o, retriever = ctx.opts, ctx.pipeline.retriever
        if o.use_multi_query:
            await self._multi_query(ctx)
        elif o.use_multi_hop:
            from app.services.rag.multihop import MultiHopRetriever

            multihop = MultiHopRetriever(retriever, model=o.model, guard=ctx.guard.chunks)
            ctx.chunks, ctx.hops = await multihop.retrieve(
                ctx.query, collection_ids=o.collection_ids, top_k=o.top_k, max_hops=o.max_hops
            )
            if o.use_reranking and ctx.chunks:
                ctx.chunks = await retriever._rerank(ctx.query, ctx.chunks, o.top_k)
        else:
            ctx.chunks = await retriever.retrieve(
                ctx.search_query, collection_ids=o.collection_ids, top_k=o.top_k, use_reranking=o.use_reranking
            )

    async def _multi_query(self, ctx: QueryContext) -> None:
        o, retriever = ctx.opts, ctx.pipeline.retriever
        try:
            queries = await ctx.pipeline.query_enhancer.multi_query_expand(ctx.query)
        except Exception:
            logger.warning("multi-query expansion failed; using plain query", exc_info=True)
            ctx.degraded.append("multi_query")
            queries = []
        queries.append(ctx.query)
        seen: set = set()
        merged: List[RetrievedChunk] = []
        for q in queries:
            for c in await retriever.retrieve(q, collection_ids=o.collection_ids, top_k=o.top_k, use_reranking=False):
                if c.chunk_id not in seen:
                    seen.add(c.chunk_id)
                    merged.append(c)
        # Re-rank the union against the *original* question.
        ctx.chunks = await retriever._rerank(ctx.query, merged, o.top_k) if o.use_reranking else merged[: o.top_k]


class BusinessRerankStage:
    """Blend relevance with weighted metadata signals (item 4b)."""

    name = "business_rerank"
    fail_soft = True

    def applies(self, ctx: QueryContext) -> bool:
        return bool(ctx.opts.boosts) and bool(ctx.chunks)

    async def run(self, ctx: QueryContext) -> None:
        from app.services.rag.ranking import MetadataBoostReranker

        ctx.chunks = await MetadataBoostReranker(ctx.opts.boosts).rerank(ctx.query, ctx.chunks, ctx.opts.top_k)


class CompressStage:
    """Contextual compression (A2): distill chunks to query-relevant content."""

    name = "compression"
    fail_soft = True

    def applies(self, ctx: QueryContext) -> bool:
        return ctx.opts.use_compression and bool(ctx.chunks)

    async def run(self, ctx: QueryContext) -> None:
        from app.services.rag.compressor import ContextualCompressor

        await guard_context(ctx)  # also covers a custom stage list without the input guard
        ctx.chunks = await ContextualCompressor().compress(ctx.query, ctx.chunks)


class GraphStage:
    """Knowledge-graph augmentation (A3): facts about entities in the query."""

    name = "graph"
    fail_soft = True

    def applies(self, ctx: QueryContext) -> bool:
        return ctx.opts.use_graph

    async def run(self, ctx: QueryContext) -> None:
        from app.services.rag.graph import GraphService

        ctx.graph_facts = await GraphService().query_facts(ctx.pipeline.db, ctx.query, ctx.opts.collection_ids)


class InputGuardStage:
    """Injection screening and PII redaction of chunks and graph facts, before a model reads them."""

    name = "input_guard"
    fail_soft = False

    def applies(self, ctx: QueryContext) -> bool:
        return ctx.guard.screens_input and bool(ctx.chunks or ctx.graph_facts)

    async def run(self, ctx: QueryContext) -> None:
        await guard_context(ctx)


class MemoryStage:
    """Bound the conversation history (item 2): running summary + token-budgeted recent window."""

    name = "conversation_memory"
    fail_soft = True

    def applies(self, ctx: QueryContext) -> bool:
        return bool(ctx.history)

    async def run(self, ctx: QueryContext) -> None:
        from app.services.rag.conversation_memory import ConversationMemory

        ctx.summary, ctx.history = await ConversationMemory(model=ctx.opts.model).prepare(ctx.history)


#: Stages timed as "retrieval" (everything that produces the context).
RETRIEVAL_STAGES: List[Stage] = [
    RouteStage(),
    HydeStage(),
    RetrieveStage(),
    BusinessRerankStage(),
    GraphStage(),
    InputGuardStage(),  # before anything that feeds document text to a model
    CompressStage(),
]

#: The full default pre-generation pipeline.
DEFAULT_STAGES: List[Stage] = [*RETRIEVAL_STAGES, MemoryStage()]


# ---------------------------------------------------------------------------------------------
# Output stages. ``may_change_answer`` tells streaming whether tokens must be held back; a stage
# without it is assumed to change the answer. It is asked before there is an answer.
# ---------------------------------------------------------------------------------------------


class ModerationStage:
    name = "moderation"
    fail_soft = False

    def applies(self, ctx: QueryContext) -> bool:
        return ctx.guard.moderates

    may_change_answer = applies

    async def run(self, ctx: QueryContext) -> None:
        ctx.answer, withheld = await ctx.guard.moderate(ctx.answer)
        if withheld:
            ctx.hops = []  # model-written text too


class PIIRedactionStage:
    name = "pii_redaction"
    fail_soft = False

    def applies(self, ctx: QueryContext) -> bool:
        return ctx.guard.redacts

    may_change_answer = applies

    async def run(self, ctx: QueryContext) -> None:
        ctx.answer = ctx.guard.redact(ctx.answer)
        ctx.hops = [ctx.guard.redact(h) for h in ctx.hops]


class GroundingStage:
    """Report invalid ``[Source N]`` numbers (free) and, if asked, unsupported claims."""

    name = "grounding"
    fail_soft = True

    def applies(self, ctx: QueryContext) -> bool:
        return True

    def may_change_answer(self, ctx: QueryContext) -> bool:
        return False

    async def run(self, ctx: QueryContext) -> None:
        sources = ["\n".join(filter(None, (c.section_title, c.content))) for c in ctx.chunks]
        await ctx.guard.ground(ctx.answer, sources)


OUTPUT_STAGES: List[Stage] = [ModerationStage(), PIIRedactionStage(), GroundingStage()]
