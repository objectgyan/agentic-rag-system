"""Retrieval benchmark: vector, keyword, hybrid and hybrid + re-ranking on a public dataset.

Loads the 2,067 passages of the SQuAD v1.1 dev set into one tenant, asks a fixed random sample
of its questions through the app's own ``HybridRetriever``, and scores whether the passage each
question was written about comes back in the top 5. Runs as the restricted ``agentrag_app`` role,
so Row-Level Security is on, exactly as it is for the API.

No API keys: embeddings and re-ranking use local models.

    # needs a migrated database sized for the embedding model (see .github/workflows/benchmark.yml)
    cd backend && python -m benchmarks.retrieval --questions 1000 --out report.json

What it does not tell you: SQuAD questions were written by people looking at the passage, each
question has one correct passage, and the passages are clean Wikipedia paragraphs. Expect lower
numbers on messy business documents, and measure those with ``app.services.rag.evaluation``.
"""

import argparse
import asyncio
import hashlib
import json
import random
import time
import urllib.request
import uuid
from pathlib import Path
from statistics import median

from sqlalchemy import create_engine
from sqlalchemy import text as sa_text

from app.core.config import settings
from app.core.database import AsyncSessionLocal, set_tenant_context, sync_url
from app.models.api_key import ApiKey  # noqa: F401  (registers the mapper relationships)
from app.models.chunk import Chunk
from app.models.collection import Collection
from app.models.document import Document
from app.models.tenant import Tenant
from app.models.user import User  # noqa: F401
from app.services.rag.embedder import EmbeddingService
from app.services.rag.evaluation.metrics import hit_at_k, mean_scores, retrieval_scores
from app.services.rag.retriever import HybridRetriever, _get_local_reranker

DATASET_URL = "https://raw.githubusercontent.com/rajpurkar/SQuAD-explorer/master/dataset/dev-v1.1.json"
DATASET_SHA256 = "95aa6a52d5d6a735563366753ca50492a658031da74f301ac5238b03966972c9"
K = 5


def load_dataset(path: Path) -> list[dict]:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(DATASET_URL, path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != DATASET_SHA256:
        raise SystemExit(f"unexpected dataset checksum {digest}")
    return json.loads(path.read_text())["data"]


async def ingest(articles: list[dict]) -> tuple[str, list[tuple[str, str]]]:
    """Store one document per article and one chunk per passage. Returns (tenant_id, [(question, chunk_id)])."""
    tenant_id = uuid.uuid4()
    embedder = EmbeddingService()
    cases: list[tuple[str, str]] = []
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, str(tenant_id))
        db.add(Tenant(id=tenant_id, name="Benchmark", slug=f"benchmark-{tenant_id.hex[:8]}"))
        await db.flush()
        collection = Collection(id=uuid.uuid4(), tenant_id=tenant_id, name="SQuAD v1.1 dev")
        db.add(collection)
        await db.flush()
        for article in articles:
            title = article["title"]
            document = Document(
                id=uuid.uuid4(), tenant_id=tenant_id, collection_id=collection.id, filename=title,
                original_filename=title, doc_type="txt", status="completed",
                chunk_count=len(article["paragraphs"]),
            )
            db.add(document)
            await db.flush()
            passages = [p["context"] for p in article["paragraphs"]]
            for i, (paragraph, vector) in enumerate(zip(article["paragraphs"], await embedder.embed_texts(passages))):
                chunk = Chunk(
                    id=uuid.uuid4(), tenant_id=tenant_id, collection_id=collection.id, document_id=document.id,
                    content=paragraph["context"], embedding=vector, chunk_index=i,
                )
                db.add(chunk)
                cases += [(qa["question"], str(chunk.id)) for qa in paragraph["qas"]]
        await db.commit()
    # Planner statistics need the table owner, not the app role.
    owner = create_engine(sync_url(settings.database_sync_url), isolation_level="AUTOCOMMIT")
    with owner.connect() as conn:
        conn.execute(sa_text("ANALYZE chunks"))
    owner.dispose()
    return str(tenant_id), cases


async def run(tenant_id: str, cases: list[tuple[str, str]]) -> dict[str, dict]:
    # The app falls back to the fused order if the re-ranker fails. Load and call it once here so
    # a broken model stops the benchmark instead of being scored as if it had worked.
    if not settings.local_reranker_model:
        raise SystemExit("set LOCAL_RERANKER_MODEL")
    _get_local_reranker(settings.local_reranker_model).predict([("warm", "up")])

    results: dict[str, dict] = {}
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, tenant_id)
        retriever = HybridRetriever(db, tenant_id)
        await retriever.embedder.embed_query("warm up")
        modes = {
            "Vector only": lambda q: retriever._dense_search(q, None, K),
            "Keyword only": lambda q: retriever._sparse_search(q, None, K),
            "Hybrid (RRF)": lambda q: retriever.retrieve(q, top_k=K, use_reranking=False),
            "Hybrid + re-ranking": lambda q: retriever.retrieve(q, top_k=K, use_reranking=True),
        }
        for name, search in modes.items():
            scores, millis, empty = [], [], 0
            for question, gold in cases:
                start = time.perf_counter()
                ids = [c.chunk_id for c in await search(question)]
                millis.append((time.perf_counter() - start) * 1000)
                empty += not ids
                scores.append({"hit@1": hit_at_k(ids, [gold], 1), **retrieval_scores(ids, [gold], K)})
            results[name] = {**mean_scores(scores), "median_ms": median(millis), "empty": empty}
            print(name, results[name], flush=True)
    return results


def markdown(report: dict) -> str:
    lines = [
        f"{report['questions']} questions over {report['passages']} passages. Embeddings: `{report['embedding_model']}`. "
        f"Re-ranker: `{report['reranker']}`.",
        "",
        f"| Retrieval | Right passage first | Right passage in top {K} | MRR@{K} | Nothing returned | Median time |",
        "|---|---|---|---|---|---|",
    ]
    for name, r in report["results"].items():
        lines.append(
            f"| {name} | {r['hit@1']:.1%} | {r[f'recall@{K}']:.1%} | {r['mrr']:.3f} "
            f"| {r['empty']} | {r['median_ms']:.0f} ms |"
        )
    return "\n".join(lines) + "\n"


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--questions", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--dataset", type=Path, default=Path("/tmp/squad-dev-v1.1.json"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    articles = load_dataset(args.dataset)
    tenant_id, cases = await ingest(articles)
    sample = random.Random(args.seed).sample(cases, min(args.questions, len(cases)))
    report = {
        "dataset": "SQuAD v1.1 dev",
        "passages": sum(len(a["paragraphs"]) for a in articles),
        "questions": len(sample),
        "seed": args.seed,
        "embedding_model": settings.default_embedding_model,
        "reranker": settings.local_reranker_model,
        "results": await run(tenant_id, sample),
    }
    if args.out:
        args.out.write_text(json.dumps(report, indent=2))
    print("\n" + markdown(report))


if __name__ == "__main__":
    asyncio.run(main())
