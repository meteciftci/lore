"""Measure labeled search quality with a real local model on fictional Markdown."""

import argparse
import json
from collections import defaultdict
from pathlib import Path
from shutil import copytree
from statistics import mean
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from lore.config import Config, load_config
from lore.core.records import parse
from lore.core.service import Service

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "search_quality"


def seed(data_root: Path) -> set[str]:
    copytree(FIXTURES / "notes", data_root / "knowledge")
    copytree(FIXTURES / "inactive", data_root, dirs_exist_ok=True)
    excluded = set()
    for path in data_root.rglob("*.md"):
        relative = path.relative_to(data_root)
        record = parse(path.read_bytes(), relative)
        if (
            record.visibility == "private" or record.metadata.get("status") == "superseded"
            or relative.parts[0] in {"archive", ".trash"}
        ):
            excluded.add(record.id)
    return excluded


def evaluate(
    service: Service, queries: list[dict], excluded: set[str], mode: str, *, verbose: bool,
) -> dict:
    groups = defaultdict(list)
    for item in queries:
        query = item["query"]
        filters = item.get("filters", {})
        if mode == "exact":
            served, hits = service.index.search_ranked(
                query, **filters, current_only=True, expand_terms=False, limit=100,
            )
        else:
            result = service.search_result(query, **filters, limit=100)
            served, hits = result["mode"], result["hits"]
        if served != ("basic" if mode == "exact" else mode):
            raise RuntimeError(f"Expected {mode} for {query!r}, got {served}.")
        ids = [hit["id"] for hit in hits]
        if excluded.intersection(ids) or (item.get("empty") and ids):
            raise RuntimeError(f"Search visibility failed for {query!r}: {ids}")
        relevant = set(item["relevant"])
        if item.get("excluded"):
            if filters or not set(item["excluded"]) <= excluded:
                raise RuntimeError(f"Invalid unfiltered visibility fixture for {query!r}.")
            if relevant and (not ids or ids[0] not in relevant):
                raise RuntimeError(f"Current decision was not ranked first for {query!r}: {ids}")
        if not relevant:
            continue
        ranks = [rank for rank, id in enumerate(ids, 1) if id in relevant]
        first = min(ranks, default=0)
        score = (sum(rank <= 5 for rank in ranks) / len(relevant),
                 1 / first if first else 0, int(0 < first <= 3))
        groups["All"].append(score)
        groups[item["category"]].append(score)
        if verbose and first != 1:
            print(f"  {mode} {query!r}: rank={first or 'miss'}, hits={ids}")
    return {name: tuple(map(mean, zip(*scores))) for name, scores in groups.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    queries = json.loads((FIXTURES / "queries.json").read_text())
    with TemporaryDirectory(prefix="lore-search-eval-") as directory:
        root = Path(directory)
        excluded = seed(root / "data")
        service = Service(Config(
            root / "data", root / "state", model_cache_dir=load_config().model_cache_dir,
        ), agent=True)
        results = {
            mode: evaluate(service, queries, excluded, mode, verbose=args.verbose)
            for mode in ("exact", "basic")
        }
        service.start_embeddings()
        try:
            deadline = monotonic() + 300
            while (status := service.search_status())["embedding"] != "ready":
                if status["embedding"] == "unavailable" or monotonic() >= deadline:
                    raise RuntimeError(status)
                sleep(0.05)
            print(f"Model {status['index']['model']} ({status['index']['dimension']} dimensions)")
            results["local"] = evaluate(service, queries, excluded, "local", verbose=args.verbose)
        finally:
            service.stop_embeddings()
    for mode, categories in results.items():
        for category, (recall, mrr, top3) in categories.items():
            print(f"{mode:5} {category:25} recall@5={recall:.3f} MRR={mrr:.3f} top-3={top3:.3f}")
    return int(any(local < basic for local, basic in zip(
        results["local"]["All"][:2], results["basic"]["All"][:2], strict=True,
    )))


if __name__ == "__main__":
    raise SystemExit(main())
