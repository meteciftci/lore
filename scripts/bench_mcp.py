"""Measure warm Streamable HTTP tool latency against 10,000 fictional notes."""

import asyncio
from dataclasses import replace
from math import ceil
from pathlib import Path
from socket import AF_INET, SOCK_STREAM, socket
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, perf_counter_ns

import httpx2
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from lore.auth import token
from lore.config import Config, load_config
from lore.core.records import serialize
from lore.server import create_app


def seed(config: Config) -> None:
    notes = config.data_root / "knowledge"
    notes.mkdir(parents=True)
    kinds = ("summary", "decision", "task", "session", "preference", "knowledge")
    for number in range(10_000):
        project = f"workshop-{number % 19}"
        kind = kinds[number % len(kinds)]
        name = f"observation-{number:05d}"
        body = (
            f"Lantern observation {number} records a fictional optical experiment. "
            "An invented workshop compared clear glass with patterned glass. "
            "The measured light pattern was recorded for the next workshop session. "
        ) * 3
        (notes / f"{name}.md").write_bytes(
            serialize(
                {
                    "id": name,
                    "title": f"Lantern observation {number}",
                    "type": kind,
                    "project": project,
                    "status": "verified",
                    "pinned": number < 38,
                },
                body,
            )
        )


async def measure(config: Config) -> dict[str, list[float]]:
    workloads = {
        "search": {"query": "lantern"},
        "get_context": {"project": "workshop-0"},
    }
    samples = {name: [] for name in workloads}
    with socket(AF_INET, SOCK_STREAM) as listener:
        listener.bind((config.host, 0))
        config = replace(config, port=listener.getsockname()[1])
        app = create_app(config)
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=config.host,
                port=config.port,
                log_level="warning",
                access_log=False,
                proxy_headers=False,
                ws="none",
            )
        )
        cold_start = perf_counter()
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(30):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("The benchmark server failed to start.")
                    await asyncio.sleep(0.01)
            url = f"http://{config.host}:{config.port}/mcp"
            headers = {"Authorization": f"Bearer {token(config.state_dir)}"}
            async with (
                httpx2.AsyncClient(headers=headers, timeout=10, trust_env=False) as http,
                Client(streamable_http_client(url, http_client=http)) as client,
            ):
                if config.search_mode == "local":
                    during = []
                    first_searchable = None
                    deadline = perf_counter() + 1800
                    while True:
                        health = (await http.get(url.removesuffix("/mcp") + "/health")).json()
                        if health["embedding"] == "ready":
                            break
                        if health["embedding"] == "unavailable":
                            raise RuntimeError(app.state.lore.search_status())
                        if perf_counter() >= deadline:
                            raise TimeoutError(app.state.lore.search_status())
                        start = perf_counter()
                        result = await client.call_tool("search", {"query": "lantern"})
                        payload = result.structured_content
                        if result.is_error or not payload:
                            raise RuntimeError("Search failed during background indexing.")
                        if payload["hits"]:
                            if first_searchable is None:
                                first_searchable = perf_counter() - cold_start
                            during.append((perf_counter() - start) * 1000)
                        await asyncio.sleep(0.5)
                    elapsed = perf_counter() - cold_start
                    progress = app.state.lore.search_status()["index"]
                    count = progress["notes_indexed"]
                    if count != 10_000 or progress["queue_length"]:
                        raise RuntimeError(progress)
                    print(
                        f"local cold reindex {count:,} notes in {elapsed:.2f} s "
                        f"({count / elapsed:.1f} notes/s including FTS startup and warmup)",
                        flush=True,
                    )
                    print(f"local first FTS hit at {first_searchable:.2f} s")
                    report("local build-time search", during)
                for iteration in range(110):
                    for name, arguments in workloads.items():
                        start = perf_counter_ns()
                        result = await client.call_tool(name, arguments)
                        elapsed_ms = (perf_counter_ns() - start) / 1_000_000
                        if result.is_error or not result.structured_content:
                            raise RuntimeError(f"{name} failed during the benchmark.")
                        if name == "search" and result.structured_content["mode"] != config.search_mode:
                            raise RuntimeError("Search unexpectedly fell back during warm measurements.")
                        if iteration >= 10:
                            samples[name].append(elapsed_ms)
        finally:
            server.should_exit = True
            await task
    return samples


def report(name: str, elapsed: list[float]) -> None:
    p95 = sorted(elapsed)[ceil(len(elapsed) * 0.95) - 1]
    print(f"{name} p50={median(elapsed):.2f} ms p95={p95:.2f} ms (n={len(elapsed)})", flush=True)


def main() -> None:
    with TemporaryDirectory(prefix="lore-mcp-bench-") as directory:
        root = Path(directory)
        config = Config(root / "data", root / "basic", search_mode="basic",
                        model_cache_dir=load_config().model_cache_dir)
        seed(config)
        for mode in ("basic", "local"):
            samples = asyncio.run(measure(replace(config, search_mode=mode, state_dir=root / mode)))
            for name, elapsed in samples.items():
                report(f"{mode} {name}", elapsed)


if __name__ == "__main__":
    main()
