# Benchmarks

Measured on 29 December 2026 by the [Retrieval benchmark](../.github/workflows/benchmark.yml) workflow, on a
standard GitHub runner with no GPU. No API keys are involved, so anyone can repeat it.

## Retrieval quality

1,000 questions, picked at random (seed 42), over the 2,067 passages of the SQuAD v1.1 dev set. Each question
was written about one passage. The score is how often that passage comes back.

| Retrieval | Right passage first | Right passage in top 5 | MRR@5 | Nothing returned | Median time |
|---|---|---|---|---|---|
| Vector only | 68.0% | 88.8% | 0.764 | 0 | 33 ms |
| Keyword only | 75.1% | 90.3% | 0.811 | 5 | 4 ms |
| Hybrid (RRF) | 74.6% | 92.5% | 0.819 | 0 | 38 ms |
| Hybrid + re-ranking | **88.1%** | **97.2%** | **0.919** | 0 | 1,540 ms |

Embeddings: `BAAI/bge-small-en-v1.5`. Re-ranker: `cross-encoder/ms-marco-MiniLM-L-6-v2`. Both run locally.

**What it shows.** Re-ranking matters most: the right passage comes first 88% of the time, up from 75%. It is
also the slow step on a CPU.

**What it doesn't show.** SQuAD is easier than most business documents: clean paragraphs, one right answer,
and questions written by people looking at the passage, which favours keyword search. These scores measure
retrieval only, not the quality of generated answers. Measure your own documents with
[`app.services.rag.evaluation`](learn/15-evaluation.md).

### What the first run found

Keyword search returned nothing for 677 of the 1,000 questions. Postgres joins the words of a query with AND,
so a full question only matched a passage containing every word of it. Plain questions now match on any word:

| Right passage in top 5 | Before | After |
|---|---|---|
| Keyword only | 28.9% | 90.3% |
| Hybrid (RRF) | 90.2% | 92.5% |
| Hybrid + re-ranking | 95.6% | 97.2% |

The cost is more candidates to re-rank: median time with re-ranking went from 739 ms to 1,540 ms on this CPU.
The fix was chosen on 1,000 different questions from the same dataset, not on the ones scored here.

## Small tenant search under row-level security

[`rls_recall_test.py`](rls_recall_test.py) stores 100,000 random vectors and searches as a tenant that owns 500 of
them. Row-level security filters rows after the vector index has picked candidates, so a small tenant can get
too few results. pgvector 1.0.0:

| Setup | Results returned, out of 10 | Empty searches, out of 100 | Other tenants' rows |
|---|---|---|---|
| Vector index only | 0.22 | 81 | 0 |
| Larger candidate list (`ef_search` 200) | 1.00 | 38 | 0 |
| Iterative scan on | 10.00 | 0 | 0 |
| Index on `tenant_id` | 10.00 | 0 | 0 |

AgentRAG has an index on `chunks.tenant_id`, which is the last row. No setup returned another tenant's data.
This test uses its own table, not the full application.

## Dataset

SQuAD v1.1, Rajpurkar et al., 2016, [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). It is
downloaded when the benchmark runs and is not included in this repository.
