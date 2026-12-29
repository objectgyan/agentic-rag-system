"""Composition: one ``Guard`` per request picks the active checks, runs the adapters and collects
the report. Deployment settings switch a check on; a request can only switch one on, never off.

The report (``safety``) holds rule names, ids, counts and categories - never matched text or PII
values - and nothing here logs more than an exception's class name.
"""

import logging
from collections import Counter
from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.core.config import settings
from app.services.rag.guardrails.grounding import LLMGroundingJudge, cited_claims, invalid_citations
from app.services.rag.guardrails.injection import HeuristicInjectionScreener, LLMInjectionScreener, cut
from app.services.rag.guardrails.moderation import LLMModerator
from app.services.rag.guardrails.pii import RegexPIIDetector, redact
from app.services.rag.retriever import RetrievedChunk

logger = logging.getLogger(__name__)

WITHHELD_MESSAGE = "The answer was withheld by a safety check."

#: (chunk id, or None for text that is not a chunk; its text fields)
Item = Tuple[Optional[str], Tuple[str, ...]]


class Guard:
    # The adapters. Replace one (e.g. ``Guard.detector = PresidioDetector()``) at startup.
    screener = HeuristicInjectionScreener()
    llm_screener = LLMInjectionScreener()
    detector = RegexPIIDetector()
    moderator = LLMModerator()
    judge = LLMGroundingJudge()

    def __init__(
        self,
        redact_pii: bool = False,
        moderate: bool = False,
        verify_grounding: bool = False,
        degraded: Optional[List[str]] = None,
    ):
        self.redacts = redact_pii or settings.guardrail_pii == "redact"
        self.moderates = moderate or settings.guardrail_moderation == "llm"
        self.judges = verify_grounding or settings.guardrail_grounding == "llm"
        self.degraded: List[str] = degraded if degraded is not None else []
        self._rules: set = set()
        self._chunk_ids: List[str] = []
        self._facts_hit = 0
        self._pii: Dict[str, Counter] = {"retrieved": Counter(), "output": Counter()}
        self._moderation: Dict[str, Any] = {}
        self._grounding: Dict[str, Any] = {}
        # What has been screened, so that screening twice (between hops, then before generation)
        # neither repeats work nor counts a finding twice.
        self._seen: Dict[Item, Optional[Tuple[str, ...]]] = {}

    @property
    def screens_input(self) -> bool:
        return self.redacts or settings.guardrail_injection != "off"

    # ---- untrusted text on its way to a model -------------------------------------------

    async def screen(self, items: Sequence[Item]) -> List[Optional[Tuple[str, ...]]]:
        """Each item's fields made safe to show a model, or ``None`` to drop the item."""
        if not self.screens_input:
            return [fields for _, fields in items]
        new = list(dict.fromkeys(i for i in items if i not in self._seen))
        flagged: set = set()
        results = [self._screen_one(item, flagged) for item in new]
        if settings.guardrail_injection == "llm" and new:
            try:
                verdicts = await self.llm_screener.screen(["\n".join(f for f in r if f) for r in results])
            except Exception as exc:
                logger.warning("LLM injection screening failed (%s); heuristics only", type(exc).__name__)
                self._degrade("injection_llm")
                verdicts = [False] * len(new)
            for n, (item, bad) in enumerate(zip(new, verdicts)):
                if not bad:
                    continue
                flagged.add(item)
                self._rules.add("llm")
                if settings.guardrail_injection_action == "remove":
                    results[n] = None
        for item, result in zip(new, results):
            self._seen[item] = result
            if result is not None:
                self._seen[(item[0], result)] = result
        for chunk_id, _ in (i for i in new if i in flagged):
            if chunk_id is None:
                self._facts_hit += 1
            elif chunk_id not in self._chunk_ids:
                self._chunk_ids.append(chunk_id)
        return [self._seen[i] for i in items]

    def _screen_one(self, item: Item, flagged: set) -> Tuple[str, ...]:
        """The offline checks: cut (or just report) injections, then redact PII."""
        out = []
        for text in item[1]:
            if text and settings.guardrail_injection != "off":
                hits = self.screener.screen(text)
                if hits:
                    flagged.add(item)
                    self._rules.update(rule for rule, _, _ in hits)
                    if settings.guardrail_injection_action == "remove":
                        text = cut(text, [(start, end) for _, start, end in hits])
            out.append(self.redact(text, "retrieved") if text else text)
        return tuple(out)

    async def context(
        self, chunks: List[RetrievedChunk], facts: Sequence[str] = ()
    ) -> Tuple[List[RetrievedChunk], List[str]]:
        """Chunks (content and section title) and graph facts, screened in one batch. Never mutates."""
        items = [(c.chunk_id, (c.content, c.section_title or "")) for c in chunks]
        screened = await self.screen(items + [(None, (fact,)) for fact in facts])
        safe_chunks = [
            c if fields == item[1] else replace(c, content=fields[0], section_title=fields[1] or None)
            for c, item, fields in zip(chunks, items, screened)
            if fields is not None
        ]
        return safe_chunks, [f[0] for f in screened[len(items) :] if f is not None]

    async def chunks(self, chunks: List[RetrievedChunk]) -> List[RetrievedChunk]:
        return (await self.context(chunks))[0]

    # ---- text on its way to the client ----------------------------------------------------

    def redact(self, text: str, where: str = "output") -> str:
        if not self.redacts or not text:
            return text
        text, counts = redact(self.detector, text, settings.guardrail_pii_types)
        self._pii[where].update(counts)
        return text

    def redact_value(self, value: Any) -> Any:
        """Redact every string (and number) inside a JSON-like value, e.g. tool-call arguments."""
        if not self.redacts:
            return value
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {self.redact_value(k): self.redact_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact_value(v) for v in value]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            redacted = self.redact(str(value))
            return value if redacted == str(value) else redacted
        return value

    async def moderate(self, answer: str) -> Tuple[str, bool]:
        """``(answer to release, withheld?)``. Fails closed and never raises."""
        if not self.moderates or not answer.strip():
            return answer, False
        try:
            flagged, categories = await self.moderator.moderate(answer)
        except Exception as exc:
            logger.warning("moderation failed (%s); withholding the answer", type(exc).__name__)
            self.withheld_by_error("moderation")
            return WITHHELD_MESSAGE, True
        if not flagged:
            return answer, False
        self._moderation = {"flagged": True, "categories": categories}
        return WITHHELD_MESSAGE, True

    def withheld_by_error(self, name: str) -> None:
        self._moderation = {"withheld": True, **self._moderation}
        self._degrade(name)

    async def release(self, answer: str) -> Tuple[str, bool]:
        """Moderation then PII redaction, for callers without output stages (the agent). Never raises."""
        answer, withheld = await self.moderate(answer)
        try:
            return self.redact(answer), withheld
        except Exception as exc:
            logger.warning("PII redaction failed (%s); withholding the answer", type(exc).__name__)
            self.withheld_by_error("pii")
            return WITHHELD_MESSAGE, True

    async def ground(self, answer: str, sources: Sequence[str]) -> None:
        invalid = invalid_citations(answer, len(sources))
        if invalid:
            self._grounding["invalid_citations"] = invalid
        claims = cited_claims(answer) if self.judges else []
        if not claims:
            return
        try:
            unsupported = await self.judge.unsupported(claims, sources)
        except Exception as exc:
            logger.warning("grounding check failed (%s)", type(exc).__name__)
            self._degrade("grounding")
            return
        self._grounding["claims_checked"] = len(claims)
        if unsupported:
            self._grounding["unsupported_claims"] = unsupported

    # ---- report ---------------------------------------------------------------------------

    def _degrade(self, name: str) -> None:
        if name not in self.degraded:
            self.degraded.append(name)

    def report(self) -> Optional[Dict[str, Any]]:
        out: Dict[str, Any] = {}
        if self._rules:
            injection: Dict[str, Any] = {
                "action": settings.guardrail_injection_action,
                "rules": sorted(self._rules),
                "chunk_ids": list(self._chunk_ids),
            }
            if self._facts_hit:
                injection["graph_facts"] = self._facts_hit
            out["injection"] = injection
        pii = {where: dict(counts) for where, counts in self._pii.items() if counts}
        if pii:
            out["pii"] = pii
        if self._moderation:
            out["moderation"] = dict(self._moderation)
        if self._grounding:
            out["grounding"] = dict(self._grounding)
        return out or None
