import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
from math import log1p

import numpy as np
from .corpus import write_json
from .lm_studio import ModelError


METHODS = ("bm25", "dense", "hybrid")
MAX_CANDIDATES = 40
RRF_K = 60
EMBEDDING_BATCH_SIZE = 12


def tokens(text):
    return re.findall(r"\d{2}\.\d{2}\.\d{2}|[^\W_]+", text.casefold().replace("ё", "е"))


def search_text(chunk):
    return f"{chunk['title']}\n{chunk['text']}"


class BM25:
    def __init__(self, chunks):
        self.postings = defaultdict(list)
        lengths = []
        for index, chunk in enumerate(chunks):
            terms = tokens(search_text(chunk))
            lengths.append(len(terms))
            for term, count in Counter(terms).items():
                self.postings[term].append((index, count))
        mean = max(1, sum(lengths) / len(lengths))
        # k1 = 1.2 and b = 0.75
        self.length_factors = [1.2 * (0.25 + 0.75 * length / mean) for length in lengths]
        self.size = len(chunks)

    def ranks(self, query, limit):
        scores = defaultdict(float)
        for term in sorted(set(tokens(query))):
            postings = self.postings.get(term, ())
            if postings:
                idf = log1p((self.size - len(postings) + 0.5) / (len(postings) + 0.5))
                for index, frequency in postings:
                    scores[index] += idf * frequency * 2.2 / (frequency + self.length_factors[index])
        return sorted(scores, key=lambda index: (-scores[index], index))[:limit]


def load_chunks(directory):
    path = directory / "chunks.json"
    if not path.exists():
        raise ValueError("Сначала создайте снимок корпуса через POST /corpus/download.")
    raw = path.read_bytes()
    chunks = json.loads(raw)
    if not chunks:
        raise ValueError("Корпус пуст. Проверьте отчёт парсинга и повторите сбор.")
    return chunks, sha256(raw).hexdigest()


def checkpoint_path(indices, digest, model):
    identity = json.dumps([digest, model.endpoint, model.embedding_model], separators=(",", ":"))
    key = sha256(identity.encode("utf-8")).hexdigest()
    return indices / ".checkpoints" / f"{key}.sqlite3"


def collect_embeddings(texts, vectors_by_text, model, notify, checkpoint):
    reused = sum(text in vectors_by_text for text in texts)
    resumed = 0
    expected_size = len(next(iter(vectors_by_text.values()))) if vectors_by_text else None
    checkpoint.parent.mkdir(parents=True, exist_ok=True)

    def check_size(size):
        nonlocal expected_size
        if not size or (expected_size is not None and size != expected_size):
            raise ModelError("Размерность эмбеддингов отличается. Проверьте модель и идентификатор.")
        expected_size = size

    def progress(processed):
        notify({"phase": "embeddings", "processed": processed, "total": len(texts),
                "reused": reused, "resumed": resumed})

    with closing(sqlite3.connect(checkpoint, timeout=30)) as database:
        database.execute("CREATE TABLE IF NOT EXISTS embeddings (position INTEGER PRIMARY KEY, vector BLOB NOT NULL)")
        for position, blob in database.execute("SELECT position, vector FROM embeddings"):
            if not 0 <= position < len(texts):
                raise ValueError("Повреждена контрольная точка индексации.")
            vector = np.frombuffer(blob, dtype="<f4")
            check_size(len(vector))
            text = texts[position]
            if text not in vectors_by_text:
                vectors_by_text[text] = vector
                resumed += 1

        missing = [(position, text) for position, text in enumerate(texts) if text not in vectors_by_text]
        progress(reused + resumed)
        for offset in range(0, len(missing), EMBEDDING_BATCH_SIZE):
            batch = missing[offset:offset + EMBEDDING_BATCH_SIZE]
            vectors = model.encode([text for _, text in batch], "passage")
            check_size(vectors.shape[1])
            with database:
                database.executemany(
                    "INSERT OR REPLACE INTO embeddings (position, vector) VALUES (?, ?)",
                    ((position, vector.astype("<f4", copy=False).tobytes())
                     for (position, _), vector in zip(batch, vectors, strict=True)),
                )
            vectors_by_text.update((text, vector) for (_, text), vector in zip(batch, vectors, strict=True))
            progress(reused + resumed + offset + len(batch))
    return {"new_embeddings": len(missing), "reused_embeddings": reused, "resumed_embeddings": resumed}


def build_index(corpus, destination, model, notify, previous=None):
    if not model.embedding_model:
        raise ModelError("Укажите --embedding-model перед построением индекса.")
    chunks, digest = load_chunks(corpus)
    if any(chunk["id"] != index for index, chunk in enumerate(chunks)):
        raise ValueError("Некорректные идентификаторы фрагментов.")

    texts = list(map(search_text, chunks))
    unique = list(dict.fromkeys(texts))
    vectors_by_text = {}
    if previous:
        prev_corpus, prev_index = previous
        meta = json.loads((prev_index / "index.json").read_text(encoding="utf-8"))
        if meta["model"] == model.embedding_model and meta.get("endpoint") == model.endpoint:
            previous_chunks, old_digest = load_chunks(prev_corpus)
            if old_digest == meta["corpus_sha256"]:
                if old_digest == digest:
                    return {**meta, "new_embeddings": 0, "reused_embeddings": len(unique),
                            "resumed_embeddings": 0}, prev_index.name
                old_vectors = np.load(prev_index / "vectors.npy", allow_pickle=False)
                vectors_by_text.update(zip(map(search_text, previous_chunks), old_vectors, strict=True))

    checkpoint = checkpoint_path(destination.parent, digest, model)
    counts = collect_embeddings(unique, vectors_by_text, model, notify, checkpoint)
    actual = np.stack([vectors_by_text[text] for text in texts])
    destination.mkdir(parents=True, exist_ok=True)
    np.save(destination / "vectors.npy", actual, allow_pickle=False)
    info = {"corpus_sha256": digest, "model": model.embedding_model, "endpoint": model.endpoint,
            "shape": list(actual.shape), **counts}
    write_json(destination / "index.json", info)
    return info, destination.name


class Retriever:
    def __init__(self, corpus, index, model):
        self.chunks, digest = load_chunks(corpus)
        self.lexical = BM25(self.chunks)
        self.model = model
        path = index / "index.json"
        metadata = json.loads(path.read_text(encoding="utf-8"))
        if metadata["corpus_sha256"] != digest:
            raise ValueError("Векторный индекс собран по другому снимку корпуса.")
        self.embedding_model = metadata["model"]
        self.vectors = np.load(index / "vectors.npy", allow_pickle=False)
        if list(self.vectors.shape) != metadata["shape"]:
            raise ValueError("Размер матрицы индекса не соответствует метаданным.")

    def rank(self, query, method="hybrid", limit=5):
        if method not in METHODS:
            raise ValueError(f"Неизвестный метод поиска: {method}")
        if not tokens(query) or limit < 1:
            return []
        if method == "bm25":
            return self.lexical.ranks(query, limit)
        return self.rank_all(query, limit)[method]

    def rank_all(self, query, limit):
        if self.model.embedding_model != self.embedding_model:
            raise ModelError("Для поиска укажите модель, которой был построен индекс: "
                             f"{self.embedding_model}")
        depth = max(limit, MAX_CANDIDATES)
        lexical = self.lexical.ranks(query, depth)
        vector = self.model.encode([query], "query")[0]
        if len(vector) != self.vectors.shape[1]:
            raise ModelError("Размерность вектора запроса отличается от индекса. Проверьте модель.")
        scores = self.vectors @ vector
        dense = np.argsort(-scores, kind="stable")[:depth].tolist()
        fused = defaultdict(float)
        for ranking in (lexical, dense):
            for rank, index in enumerate(ranking[:MAX_CANDIDATES], 1):
                fused[index] += 1 / (RRF_K + rank)
        hybrid = sorted(fused, key=lambda index: (-fused[index], index))
        return {"bm25": lexical[:limit], "dense": dense[:limit], "hybrid": hybrid[:limit]}

    def retrieve(self, query, method="hybrid", limit=5):
        return [self.chunks[index] for index in self.rank(query, method, limit)]
