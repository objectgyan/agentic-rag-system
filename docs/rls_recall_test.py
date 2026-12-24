"""Does row level security starve small tenants in a pgvector HNSW search?

Loads 100,000 random 64 dimension vectors. One tenant owns 500 of them (0.5%).
Runs 100 random top 10 searches as that tenant, through a non owner role with
RLS forced, and counts how many rows come back.

Needs an empty database with pgvector 0.8 or later, and psql on the PATH:
    python3 rls_recall_test.py "postgresql://postgres@localhost:5432/rls_test"
It creates a table named chunks and a role named rls_app. Don't point it at real data.
"""
import random, subprocess, sys

dsn = sys.argv[1]
SMALL, LARGE = (f"00000000-0000-0000-0000-{n:012d}" for n in (7, 1))

def psql(sql):
    r = subprocess.run(["psql", dsn, "-qAt", "-v", "ON_ERROR_STOP=1"], input=sql, capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr)
    return r.stdout

psql("""
CREATE EXTENSION IF NOT EXISTS vector;
CREATE ROLE rls_app;
CREATE TABLE chunks (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, tenant_id uuid NOT NULL, embedding vector(64) NOT NULL);
SELECT setseed(0.42);
INSERT INTO chunks (tenant_id, embedding)
SELECT ('00000000-0000-0000-0000-' || lpad((CASE WHEN g % 200 = 0 THEN 7 WHEN g % 200 < 20 THEN 8 + (g % 200) ELSE 1 END)::text, 12, '0'))::uuid,
       (SELECT array_agg(random() - 0.5) FROM generate_series(1, 64) WHERE g > 0)::vector
FROM generate_series(1, 100000) g;
CREATE INDEX ON chunks USING hnsw (embedding vector_cosine_ops);
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON chunks USING (tenant_id = current_setting('app.current_tenant')::uuid);
GRANT SELECT ON chunks TO rls_app;
ANALYZE chunks;
""")

random.seed(1)
queries = ["[" + ",".join(f"{random.random() - 0.5:.4f}" for _ in range(64)) + "]" for _ in range(100)]

def run(label, tenant, settings):
    sql = "LOAD 'vector'; SET ROLE rls_app;\n" + "".join(
        f"BEGIN; {settings} SELECT set_config('app.current_tenant', '{tenant}', true) \\g /dev/null\n"
        f"SELECT 'N', count(*), count(*) FILTER (WHERE tenant_id <> '{tenant}') FROM "
        f"(SELECT tenant_id FROM chunks ORDER BY embedding <=> '{q}' LIMIT 10) t; COMMIT;\n" for q in queries)
    rows = [l.split("|") for l in psql(sql).splitlines() if l.startswith("N|")]
    got = [int(r[1]) for r in rows]
    print(f"{label:48} avg {sum(got)/len(got):5.2f} of 10 | empty {got.count(0):3} of {len(got)} | other tenants' rows {sum(int(r[2]) for r in rows)}")

print("pgvector", psql("SELECT extversion FROM pg_extension WHERE extname = 'vector'").strip())
OFF, ON = "SET LOCAL hnsw.iterative_scan = off;", "SET LOCAL hnsw.iterative_scan = strict_order;"
run("small tenant, iterative scan off", SMALL, OFF)
run("small tenant, off, ef_search 200", SMALL, OFF + " SET LOCAL hnsw.ef_search = 200;")
run("small tenant, iterative scan on", SMALL, ON)
run("large tenant, iterative scan off", LARGE, OFF)
psql("CREATE INDEX ON chunks (tenant_id); ANALYZE chunks;")
run("small tenant, off, with an index on tenant_id", SMALL, OFF)
