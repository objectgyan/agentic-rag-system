# Status: what works, how it is tested, and known limits

AgentRAG is a reference build. It runs locally and in Docker, and it has not been used in production by
real users. This page says what backs each claim, so you can check it yourself.

## Tested on every pull request

| Claim | How it is checked |
|---|---|
| One tenant can't read another's rows, even with an explicit cross-tenant `WHERE` | [`test_rls_integration.py`](../backend/tests/test_rls_integration.py), against a live Postgres as the restricted app role |
| Writes without a matching tenant are refused | Same file |
| The tenant setting survives a commit and doesn't leak through the connection pool | Same file |
| Through the running API, a second tenant can't query, find or open the first tenant's data | [`run_e2e.py`](../e2e/run_e2e.py), against the full Docker stack |
| Upload → ingest → query → cited answer works, plain and streamed | Same script, with local embeddings and a stub in place of the LLM |
| Role checks and private collections | [`test_rbac.py`](../backend/tests/test_rbac.py), [`test_access.py`](../backend/tests/test_access.py) |
| Agent retrieval stays inside the collections the request was authorized for | [`test_agent_loop.py`](../backend/tests/test_agent_loop.py) |
| Known-vulnerable dependencies fail the build | `pip-audit` and `npm audit` in [CI](../.github/workflows/ci.yml) |

The `users` and `tenants` tables have no row-level policy, because they are read at login before a tenant
is known. Application code scopes them.

## Known limits

- **No production history.** No real users, no uptime record and no load test.
- **Prompt injection is only partly covered.** Agent tools never evaluate model output as code, and
  their scope comes from the request. Retrieved text is not screened for injected instructions.
- **No PII redaction or output moderation.**
- **No independent security review.** The isolation tests were written alongside the code.
- **The restricted database role ships with a development password** (migration 004). Set your own
  before deploying.
- **Not built:** Google and GitHub sign-in, speaker diarization, video frame analysis, and agents defined
  in YAML.

## More

- [Architecture](ARCHITECTURE.md)
- [Hardening log](PRODUCTION_ROADMAP.md): problems found during development and how each was fixed
- [Small tenant recall test](rls_recall_test.py): how row-level security interacts with vector indexes
