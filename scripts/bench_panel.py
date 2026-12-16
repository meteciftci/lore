"""Measure warm authenticated panel responses on the 10,000-note benchmark vault."""

import argparse
import re
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep, time

from bench_mcp import seed
from starlette.testclient import TestClient

from lore.config import Config, load_config
from lore.server import create_app
from lore.web.auth import totp_code

_ORIGIN = "http://127.0.0.1"
_PAGES = (
    "/",
    "/arama",
    "/arama?q=lantern",
    "/projeler",
    "/proje-detay?proje=workshop-0",
    "/dosyalar?dizin=knowledge",
    "/kisisel",
    "/bilgi",
    "/gorevler",
    "/gelen-kutusu",
    "/arsiv",
    "/cop-kutusu",
    "/ajanlar",
    "/ayarlar",
    "/sistem",
    "/editor?id=observation-00000",
)


def measure(config: Config, iterations: int) -> None:
    app = create_app(config)
    secret, _, _ = app.state.panel.credentials.configure()
    samples = {path: [] for path in _PAGES}
    writes = {name: [] for name in ("pin", "unpin", "verify", "unverify", "editor save", "new note")}
    with TestClient(app, base_url=_ORIGIN, follow_redirects=False) as client:
        if config.search_mode == "local":
            deadline = monotonic() + 1800
            while monotonic() < deadline:
                status = app.state.lore.search_status()
                if status["embedding"] == "unavailable":
                    raise RuntimeError(status)
                if status["embedding"] == "ready" and status["index"]["notes_indexed"] == 10_000:
                    break
                sleep(0.25)
            else:
                raise TimeoutError("The local index did not become ready.")
        form = client.get("/giris")
        csrf = re.search(r'name="csrf"[^>]* value="([^"]+)"', form.text)[1]
        response = client.post(
            "/giris",
            data={"csrf": csrf, "code": totp_code(secret, int(time()) // 30)},
            headers={"Origin": _ORIGIN},
        )
        if response.status_code != 303 or response.headers.get("location") != "/":
            raise RuntimeError(f"Benchmark authentication failed: {response.status_code}")
        for iteration in range(iterations + 5):
            for path, timings in samples.items():
                started = perf_counter()
                response = client.get(path)
                elapsed = (perf_counter() - started) * 1000
                if response.status_code != 200:
                    raise RuntimeError(f"{path} returned {response.status_code}")
                if iteration >= 5:
                    timings.append(elapsed)
        panel = app.state.panel
        csrf = re.search(r'name="csrf"[^>]* value="([^"]+)"', client.get("/").text)[1]
        headers = {"Origin": _ORIGIN, "HX-Request": "true"}

        def write(name, path, data):
            started = perf_counter()
            response = client.post(path, data={"csrf": csrf, **data}, headers=headers)
            elapsed = (perf_counter() - started) * 1000
            if response.status_code not in {200, 204, 303}:
                raise RuntimeError(f"{name} returned {response.status_code}")
            if iteration >= 5:
                writes[name].append(elapsed)

        note = panel.data.read("observation-00000", None)
        for iteration in range(iterations + 5):
            for name in ("pin", "unpin", "verify", "unverify"):
                note = panel.service.store.read(note.path)
                write(name, "/eylem/" + name, {
                    "view": "home", "path": str(note.path), "id": note.id,
                    "expected_revision": note.revision,
                })
            note = panel.service.store.read(note.path)
            write("editor save", "/editor", {
                "path": str(note.path), "id": note.id, "expected_revision": note.revision,
                "title": note.title, "type": note.metadata.get("type") or "note",
                "source": note.metadata.get("source") or "user",
                "body": note.content + "\nbench",
            })
            write("new note", "/yeni-not", {
                "title": f"Bench note {iteration}", "type": "note", "body": "bench body",
            })

    print(f"10,000 notes · {config.search_mode} · {iterations} warm requests per page")
    print(f"{'Page':<39} {'p50 ms':>8} {'p95 ms':>8} {'max ms':>8}")
    for path, timings in samples.items():
        p95 = sorted(timings)[ceil(len(timings) * 0.95) - 1]
        print(f"{path:<39} {median(timings):8.2f} {p95:8.2f} {max(timings):8.2f}")
    print(f"\n{'Write action':<39} {'p50 ms':>8} {'p95 ms':>8} {'max ms':>8}")
    for name, timings in writes.items():
        p95 = sorted(timings)[ceil(len(timings) * 0.95) - 1]
        print(f"{name:<39} {median(timings):8.2f} {p95:8.2f} {max(timings):8.2f}")
        if p95 >= 150:
            raise RuntimeError(f"{name} p95 {p95:.1f} ms exceeds 150 ms")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("basic", "local"), default="basic")
    parser.add_argument("--iterations", type=int, default=40)
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("--iterations must be positive")
    with TemporaryDirectory(prefix="lore-panel-bench-") as directory:
        root = Path(directory)
        config = Config(
            root / "data",
            root / "state",
            search_mode=args.mode,
            model_cache_dir=load_config().model_cache_dir,
        )
        seed(config)
        measure(config, args.iterations)


if __name__ == "__main__":
    main()
