#!/usr/bin/env python3
"""Seed dataset/vector_seed.json into Orloj's pgvector-backed case-history-memory.

Orloj's Memory API is read-only for entries (list/search) -- the only
write path is an agent's own memory.write/memory.ingest tool call, which
would mean 18+ slow sequential LLM turns just to load static seed data.
Instead this inserts directly into the same table Orloj's PgvectorBackend
creates and reads (see runtime/persistent_memory_pgvector.go: table
"orloj_memory", columns key/value/embedding), computing embeddings the same
way Orloj would (Ollama's OpenAI-compatible /v1/embeddings, same model
configured on nomic-embed-stub). This must be re-run if the memory table is
ever dropped/recreated.

Usage: python3 scripts/seed_vector_memory.py
"""
import json
import pathlib
import subprocess
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
OLLAMA_URL = "http://127.0.0.1:11434/v1/embeddings"
EMBED_MODEL = "nomic-embed-text"
TABLE = "orloj_memory"


def sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def embed(text: str) -> list[float]:
    req = urllib.request.Request(
        OLLAMA_URL,
        data=json.dumps({"model": EMBED_MODEL, "input": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        data = json.load(resp)
    return data["data"][0]["embedding"]


def main():
    entries = json.loads((ROOT / "dataset" / "vector_seed.json").read_text())
    dim = len(embed("dimension probe"))

    ddl = (
        "CREATE EXTENSION IF NOT EXISTS vector;\n"
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL, embedding vector(%d), "
        "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now());\n"
        f"CREATE INDEX IF NOT EXISTS {TABLE}_embedding_idx ON {TABLE} "
        "USING hnsw (embedding vector_cosine_ops);\n"
    ) % dim
    subprocess.run(
        ["docker", "exec", "-i", "poc-postgres-1", "psql", "-U", "orloj", "-d", "orloj"],
        input=ddl.encode(),
        check=True,
    )

    inserted = 0
    for entry in entries:
        value = (
            f"case_id: {entry['case_id']} | outcome: {entry['outcome']} | "
            f"industry: {entry['industry']} | mitigants: {', '.join(entry['mitigants']) or 'none'} | "
            f"rejection_reason: {entry['rejection_reason'] or 'n/a'} | {entry['embedding_text']}"
        )
        vec = embed(value)
        vec_literal = "[" + ",".join(str(x) for x in vec) + "]"
        sql = (
            f"INSERT INTO {TABLE} (key, value, embedding, updated_at) VALUES "
            f"({sql_str(entry['case_id'])}, {sql_str(value)}, {sql_str(vec_literal)}::vector, now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
            "embedding = EXCLUDED.embedding, updated_at = now();\n"
        )
        subprocess.run(
            ["docker", "exec", "-i", "poc-postgres-1", "psql", "-U", "orloj", "-d", "orloj"],
            input=sql.encode(),
            check=True,
        )
        inserted += 1
        print(f"seeded {entry['case_id']}")

    print(f"done: {inserted} entries, dimension={dim}")


if __name__ == "__main__":
    main()
