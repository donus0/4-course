import re
from pathlib import Path
from statistics import mean
from time import perf_counter

from .corpus import DATA, write_json
from .project import read_json
from .search import METHODS


QUESTIONS = Path(__file__).resolve().parents[1] / "evaluation" / "questions.json"
K = 5


def normalize(text):
    return re.sub(r"\s+", " ", text.casefold().replace("ё", "е")).strip()


def relevant(chunk, labels):
    text = normalize(chunk["text"])
    return any(
        chunk["source"] == label["url"]
        and (not label.get("location") or chunk["location"] == label["location"])
        and all(normalize(phrase) in text for phrase in label["contains"])
        for label in labels
    )


def evaluate(project, notify):
    questions = read_json(QUESTIONS)
    if not questions:
        raise ValueError("Нет набора контрольных вопросов.")
    retriever, active = project.retriever()
    details = []
    for offset, item in enumerate(questions, 1):
        labels = item["evidence"]
        gold = {chunk["id"] for chunk in retriever.chunks if relevant(chunk, labels)}
        if not gold:
            raise ValueError(f"Вопрос {item['id']}: эталонный фрагмент отсутствует в этом снимке корпуса.")
        start = perf_counter()
        rankings = retriever.rank_all(item["question"], len(retriever.chunks))
        line = {"id": item["id"], "question": item["question"], "gold": sorted(gold),
                "combined_ms": round(1000 * (perf_counter() - start), 2), "methods": {}}
        for name, ranking in rankings.items():
            rank = next((position for position, index in enumerate(ranking, 1) if index in gold), None)
            line["methods"][name] = {
                "recall_at_5": len(gold.intersection(ranking[:K])) / len(gold),
                "reciprocal_rank": 1 / rank if rank else 0,
                "first_relevant_rank": rank,
                "top_5": ranking[:K],
            }
        details.append(line)
        notify({"phase": "evaluation", "processed": offset, "total": len(questions)})
    metrics = {}
    for name in METHODS:
        measures = [line["methods"][name] for line in details]
        metrics[name] = {
            "recall_at_5": mean(row["recall_at_5"] for row in measures),
            "mrr": mean(row["reciprocal_rank"] for row in measures),
        }
    results = {"corpus": active["corpus"], "index": active["index"], "model": active["model"],
               "questions": len(questions), "metrics": metrics, "details": details}
    write_json(DATA / "evaluation.json", results)
    return results
