import json
from threading import Lock
from uuid import uuid4

from .corpus import DATA, crawl, ocr_available, write_json
from .lm_studio import NO_ANSWER
from .search import Retriever, build_index, checkpoint_path


PROBLEMS = frozenset({"error", "empty", "partial"})


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def corpus_dir(key):
    return DATA / "corpora" / key


def index_dir(key):
    return DATA / "indices" / key


def brief(manifest):
    return {name: manifest[name] for name in ("created_at", "online_check", "statuses", "chunks")}


def incomplete(manifest):
    return [source for source in manifest["sources"] if source["status"] in PROBLEMS]


class Project:
    def __init__(self, models):
        self.models = models
        self.index_lock = Lock()
        self.loaded = None
        self.loaded_key = None

    def state(self):
        candidate = read_json(DATA / "candidate.json")
        active = read_json(DATA / "active.json")
        if candidate:
            candidate["manifest"] = brief(self.manifest(candidate["corpus"]))
        if active:
            active["manifest"] = brief(self.manifest(active["corpus"]))
        return {
            "candidate": candidate, "active": active, "ocr_ready": ocr_available(),
            "embedding_model": self.models.embedding_model, "chat_model": self.models.chat_model,
            "lm_url": self.models.endpoint,
        }

    def manifest(self, key=None):
        if key is None:
            candidate = read_json(DATA / "candidate.json")
            if not candidate:
                raise ValueError("Снимок ещё не создан. Выполните POST /corpus/download.")
            key = candidate["corpus"]
        return read_json(corpus_dir(key) / "manifest.json")

    def download(self, cached, notify):
        key = uuid4().hex
        data = crawl(corpus_dir(key), refresh=not cached, notify=notify)
        candidate = {"corpus": key}
        write_json(DATA / "candidate.json", candidate)
        active = read_json(DATA / "active.json")
        old = self.manifest(active["corpus"]) if active else None
        old_hashes = {item["url"]: item.get("sha256") for item in old["sources"]} if old else {}
        new_hashes = {item["url"]: item.get("sha256") for item in data["sources"]}
        return {
            **candidate, **brief(data), "problem_count": len(incomplete(data)),
            "new": len(new_hashes.keys() - old_hashes.keys()),
            "removed": len(old_hashes.keys() - new_hashes.keys()),
            "changed": sum(new_hashes[url] != old_hashes[url] for url in new_hashes.keys() & old_hashes),
        }

    def build(self, allow_incomplete, notify):
        candidate = read_json(DATA / "candidate.json")
        if not candidate:
            raise ValueError("Сначала выполните POST /corpus/download.")
        corpus_key = candidate["corpus"]
        manifest = self.manifest(corpus_key)
        problems = incomplete(manifest)
        if problems and not allow_incomplete:
            raise ValueError(f"Есть проблемные источники ({len(problems)}). См. GET /corpus/manifest. "
                             "Повторите сбор или явно передайте allow_incomplete=true.")
        active = read_json(DATA / "active.json")
        previous = (corpus_dir(active["corpus"]), index_dir(active["index"])) if active else None
        key = uuid4().hex
        info, index_key = build_index(corpus_dir(corpus_key), index_dir(key), self.models, notify, previous)
        result = {"corpus": corpus_key, "index": index_key, "problem_count": len(problems), **info}
        write_json(DATA / "active.json", result)
        try:
            checkpoint_path(index_dir(key).parent, info["corpus_sha256"], self.models).unlink(missing_ok=True)
        except OSError:
            result["checkpoint_retained"] = True
        return result

    def update(self, allow_incomplete, notify):
        result = self.download(cached=False, notify=notify)
        return {"download": result, "index": self.build(allow_incomplete, notify)}

    def retriever(self):
        active = read_json(DATA / "active.json")
        if not active:
            raise ValueError("Активного индекса пока нет. Выполните POST /index/build.")
        with self.index_lock:
            if self.loaded_key != active["index"]:
                self.loaded = Retriever(corpus_dir(active["corpus"]), index_dir(active["index"]), self.models)
                self.loaded_key = active["index"]
            return self.loaded, active

    def search(self, question, method, limit):
        retriever, active = self.retriever()
        evidence = ranked_sources(retriever.retrieve(question, method, limit))
        return {"corpus": active["corpus"], "method": method, "sources": evidence}

    def ask(self, question, method, limit):
        result = self.search(question, method, limit)
        answer, citations = NO_ANSWER, []
        if result["sources"]:
            answer, citations = self.models.generate(question, result["sources"])
        return {"question": question, **result, "answer": answer, "citations": citations}


def ranked_sources(chunks):
    sources = []
    for rank, chunk in enumerate(chunks, 1):
        url = chunk["source"]
        if chunk["kind"] == ".pdf" and chunk["location"].isdigit():
            url += f"#page={chunk['location']}"
        sources.append({**chunk, "rank": rank, "url": url})
    return sources
