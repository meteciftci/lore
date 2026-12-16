"""Measure FTS5 rebuild and warm search on 10,000 fictional Markdown notes."""

from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from lore.core.index import Index
from lore.core.store import Store

TOPICS = (
    "Gece gözlemi ve ışık ölçümü",
    "Güneş enerjisi için çözüm",
    "Yağmur suyu ve bahçe tasarımı",
    "Dağ yürüyüşü ve göl haritası",
    "Solar battery maintenance",
    "Harbor weather forecast",
    "Fictional library catalog",
    "Garden soil and irrigation",
    "Mountain rescue rehearsal",
    "Clockwork observatory calibration",
)
QUERIES = (
    "cozum",
    "ISIK",
    "güneş enerjisi",
    "gol haritasi",
    "yagmur suyu",
    "battery",
    "harbor forecast",
    "library catalog",
    "soil irrigation",
    "mountain rehearsal",
    "observatory calibration",
    "battery 1234",
    "nonexistent unicorn",
)


def main() -> None:
    with TemporaryDirectory(prefix="lore-bench-") as temporary:
        base = Path(temporary)
        store = Store(base / "data")
        for number in range(10_000):
            topic = TOPICS[number % len(TOPICS)]
            project = f"fiction-{number % 40:02d}"
            folder = store.root / "projects" / project / "notes"
            folder.mkdir(exist_ok=True, parents=True)
            (folder / f"field-note-{number}.md").write_text(
                f"---\nid: fiction-{number}\ntitle: {topic} {number}\ntype: note\n"
                f"project: {project}\nstatus: verified\nsource: fictional\n"
                'created: "2026-01-01T00:00:00Z"\nupdated: "2026-01-01T00:00:00Z"\n'
                f"tags: [fiction, fieldwork]\nvisibility: normal\n---\n\n"
                f"# {topic}\n\nFictional field report {number} from project {project}.\n"
                "The crew compared observations, verified the readings, and collected notes.\n",
                encoding="utf-8",
            )

        index = Index(store, base / "state")
        started = perf_counter()
        count = index.rebuild()
        elapsed = perf_counter() - started
        assert count == 10_000
        for query in QUERIES:
            index.search(query)
        latencies = []
        for _ in range(20):
            for query in QUERIES:
                started = perf_counter()
                index.search(query)
                latencies.append((perf_counter() - started) * 1_000)
        p95 = sorted(latencies)[ceil(len(latencies) * 0.95) - 1]
        print(f"Reindexed {count:,} fictional notes in {elapsed:.3f} s")
        print(f"Search over {len(latencies)} samples in a warm process")
        print(f"p50 {median(latencies):.3f} ms, p95 {p95:.3f} ms")


if __name__ == "__main__":
    main()
