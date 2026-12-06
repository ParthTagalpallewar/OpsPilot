"""Build a versioned runbook index and score passages locally with cosine similarity."""

import hashlib
import logging
from functools import lru_cache
from pathlib import Path
from time import monotonic

from opspilot.config import database_dsn

MODEL = "BAAI/bge-small-en-v1.5"
REPOSITORY = "Qdrant/bge-small-en-v1.5-onnx-Q"
REVISION = "aa8f8b060edb00e03bfdd08813a2949946c8ba55"
MODEL_FILES = [
    "config.json",
    "tokenizer.json",
    "special_tokens_map.json",
    "tokenizer_config.json",
    "model_optimized.onnx",
]
CATALOG_PATH = Path(__file__).parents[2] / "runbooks.json"


# The worker loads its catalog at startup. Pin the same file version for retrieval.
CATALOG_SHA256 = hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest()


def encoder():
    from fastembed import TextEmbedding
    from huggingface_hub import snapshot_download

    snapshot = snapshot_download(
        REPOSITORY, revision=REVISION, allow_patterns=MODEL_FILES, local_files_only=True
    )
    return TextEmbedding(
        MODEL, specific_model_path=snapshot, local_files_only=True, threads=1
    )


def prepare_index():
    from huggingface_hub import snapshot_download

    from opspilot.apps.worker.runbooks import RunbookCatalog

    snapshot_download(
        REPOSITORY,
        revision=REVISION,
        allow_patterns=MODEL_FILES,
    )
    content = CATALOG_PATH.read_bytes()
    catalog = RunbookCatalog.model_validate_json(content)
    passages = [
        ". ".join([e.title, *e.examples, *e.keywords, e.check])
        for e in catalog.runbooks
    ]
    model = encoder()
    vectors = {
        e.id: vector.tolist()
        for e, vector in zip(catalog.runbooks, model.embed(passages), strict=True)
    }
    import psycopg
    from psycopg.types.json import Jsonb

    from opspilot.investigations import InvestigationStore

    dsn = database_dsn()
    InvestigationStore(dsn).initialize_schema()
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(
            """INSERT INTO runbook_embedding_indexes
               (model, model_revision, catalog_sha256, catalog_version, vectors)
               VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            (
                MODEL,
                REVISION,
                hashlib.sha256(content).hexdigest(),
                catalog.version,
                Jsonb(vectors),
            ),
        )
    return f"PostgreSQL runbook index ready: {len(vectors)} guides (v{catalog.version})"


@lru_cache(maxsize=1)
def load_index():
    import numpy as np
    import psycopg

    with psycopg.connect(database_dsn(), connect_timeout=5) as conn:
        row = conn.execute(
            """SELECT vectors FROM runbook_embedding_indexes
               WHERE model=%s AND model_revision=%s AND catalog_sha256=%s""",
            (MODEL, REVISION, CATALOG_SHA256),
        ).fetchone()
    if row is None:
        raise LookupError("Runbook index has not been prepared")
    vectors = {}
    for key, values in row[0].items():
        vector = np.array(values, dtype=float)
        if vector.shape != (384,) or not np.isfinite(vector).all() or not vector.any():
            raise ValueError("Invalid runbook embedding")
        vectors[key] = vector / np.linalg.norm(vector)
    return encoder(), vectors


_retry_after = 0.0


def available_index():
    global _retry_after
    if monotonic() < _retry_after:
        return None
    try:
        import psycopg
    except ImportError:
        return None
    try:
        return load_index()
    except (
        ImportError,
        OSError,
        ValueError,
        LookupError,
        RuntimeError,
        psycopg.Error,
    ) as exc:
        _retry_after = monotonic() + 30
        logging.getLogger(__name__).warning(
            "Using text runbook search: %s", type(exc).__name__
        )
        return None


def cosine_scores(text: str) -> dict[str, float]:
    index = available_index()
    if index is None or not text.strip():
        return {}
    return _cached_scores(text)


@lru_cache(maxsize=128)
def _cached_scores(text):
    import numpy as np

    model, vectors = load_index()
    query = next(iter(model.embed([text])))
    query = query / np.linalg.norm(query)
    return {key: float(vector @ query) for key, vector in vectors.items()}


if __name__ == "__main__":
    print(prepare_index())
