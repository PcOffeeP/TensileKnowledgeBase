"""Dense adapters; Chroma never owns the source text."""

import hashlib
import json
import math

from .tokenizer import tokenize


def hash_vector(text, backend):
    vector = [0.0] * 256
    for term in tokenize(text, backend):
        digest = hashlib.blake2b(term.encode(), digest_size=2).digest()
        vector[digest[0]] += 1 if digest[1] & 1 else -1
    length = math.hypot(*vector)
    if not length:
        vector[0] = 1.0
        return vector
    return [v / length for v in vector]


def encoder(manifest, embedder):
    if embedder is not None:
        return embedder
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(
        manifest["embedding_model"], revision=manifest["embedding_revision"]
    )
    return lambda texts: model.encode(texts, normalize_embeddings=True).tolist()


def collection(directory, create=False):
    import chromadb
    from chromadb.config import Settings

    client = chromadb.PersistentClient(
        path=str(directory / "chroma"), settings=Settings(anonymized_telemetry=False)
    )
    if create:
        return client.create_collection(
            "chunks", metadata={"hnsw:space": "cosine"}, embedding_function=None
        )
    return client.get_collection("chunks", embedding_function=None)


def write_dense(directory, manifest, rows, docs, embedder):
    if manifest["dense_backend"] == "local_hash":
        vectors = {
            r["chunk_id"]: hash_vector(r["content"], manifest["tokenizer_backend"]) for r in rows
        }
        file = directory / "dense_vectors.json"
        file.write_text(json.dumps(vectors))
        ids = json.loads(file.read_text()).keys()
    elif manifest["dense_backend"] == "chroma_bge_m3":
        coll = collection(directory, create=True)
        encode = encoder(manifest, embedder)
        for start in range(0, len(rows), 128):
            batch = rows[start : start + 128]
            ids = [r["chunk_id"] for r in batch]
            coll.add(
                ids=ids,
                embeddings=encode([r["content"] for r in batch]),
                metadatas=[
                    {k: v for k, v in docs[i]["metadata"].items() if v is not None} for i in ids
                ],
            )
        ids = coll.get(include=[])["ids"]
    else:
        raise ValueError("unknown dense backend")
    if set(ids) != docs.keys():
        raise ValueError("incomplete dense generation")


def scorer(directory, manifest, embedder):
    if manifest["dense_backend"] == "local_hash":
        vectors = json.loads((directory / "dense_vectors.json").read_text())

        def score(query, ids, filters):
            q = hash_vector(query, manifest["tokenizer_backend"])
            return {i: math.fsum(x * y for x, y in zip(q, vectors[i], strict=True)) for i in ids}
    else:
        coll = collection(directory)
        encode = encoder(manifest, embedder)

        def score(query, ids, filters):
            clauses = [{k: v} for k, v in filters.items()]
            where = {"$and": clauses} if len(clauses) > 1 else next(iter(clauses), None)
            result = coll.query(
                query_embeddings=encode([query]),
                where=where,
                n_results=len(ids),
                include=["distances"],
            )
            return {i: 1 - d for i, d in zip(result["ids"][0], result["distances"][0], strict=True)}

    return score
