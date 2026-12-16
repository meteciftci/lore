import json
import runpy
import sqlite3
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from importlib.metadata import version
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import pytest

from lore.config import Config, load_config
from lore.core.chunks import chunk_note
from lore.core.embeddings import MODEL, Embeddings, FastEmbedder
from lore.core.index import reciprocal_rank
from lore.core.service import Service


class FakeEmbedder:
    provider = "test"
    model = "fixture"
    version = "1"
    dimension = 2
    token_limit = 100

    def __init__(self):
        self.batches = []

    def count(self, text):
        return len(text.split())

    def embed(self, texts):
        self.batches.append(tuple(texts))
        return [
            struct.pack(f"<{self.dimension}f", *(vector + (0,) * (self.dimension - 2)))
            for text in texts
            for vector in [(1, 0) if any(word in text for word in ("harbor", "liman")) else (0, 1)]
        ]


def wait_for(predicate):
    deadline = monotonic() + 4
    while not predicate():
        assert monotonic() < deadline
        sleep(0.01)


def idle(service, count):
    status = service.search_status()
    return (
        status["embedding"] == "ready"
        and status["index"]["notes_indexed"] == count
        and status["index"]["queue_length"] == 0
    )


def new_service(tmp_path, **settings):
    return Service(Config(tmp_path / "data", tmp_path / "state", **settings), agent=True)


def test_markdown_chunks_keep_metadata_and_respect_token_limit():
    body = (
        "## First\n\nA short paragraph.\n\nAnother short paragraph.\n\n"
        "### Nested\n\n" + "long paragraph " * 28 + "\n\n"
        "```md\n# This is code\n```\n\nNext section\n------------\n\nA final paragraph."
    )

    def count(text):
        return len(text.split())
    chunks = list(chunk_note("note-id", "Light", ["optics"], body, count, limit=20))
    assert all(chunk.note_id == "note-id" and count(chunk.text) <= 20 for chunk in chunks)
    assert [chunk.index for chunk in chunks] == list(range(len(chunks)))
    assert chunks[0].heading == ("First",)
    assert chunks[0].text == "Light\noptics\nFirst\n\nA short paragraph.\n\nAnother short paragraph."
    assert all(chunk.heading == ("First", "Nested") for chunk in chunks[1:-1])
    assert sum(chunk.text.split().count("long") for chunk in chunks) == 28
    assert sum(chunk.text.split().count("paragraph") for chunk in chunks[1:]) == 28
    assert chunks[-1].heading == ("Next section",)


def test_rrf_ranks_each_note_once():
    assert reciprocal_rank(["one", "one", "two"], ["two", "three", "three"]) == [
        "two", "one", "three",
    ]


def test_basic_never_calls_factory_and_local_falls_back(tmp_path):
    attempts = []

    def failed():
        attempts.append(True)
        raise RuntimeError("model missing")

    basic = new_service(tmp_path, search_mode="basic")
    basic.start_embeddings(failed)
    assert basic.embeddings is None
    assert not attempts
    assert basic.search_result("lantern") == {"mode": "basic", "hits": []}

    service = new_service(tmp_path)
    note = service.create_note("Lantern", content="Fictional details.")
    release = Event()

    def delayed_failure():
        assert release.wait(5)
        return failed()

    service.start_embeddings(delayed_failure)
    try:
        assert service.search_status()["embedding"] == "loading"
        result = service.search_result("lantern")
        assert result["mode"] == "basic"
        assert result["hits"][0]["id"] == note.id
        release.set()
        wait_for(lambda: service.search_status()["embedding"] == "unavailable")
        assert service.search_result("lantern") == result
        assert service.search_status()["index"]["last_error"] == "RuntimeError: model missing"
        # A delayed readiness transition cannot revive a terminally unavailable worker.
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(service.embeddings._set_state, "ready").result(timeout=2)
        assert service.search_status()["embedding"] == "unavailable"
        assert len(attempts) == 3
    finally:
        release.set()
        service.stop_embeddings()


def test_vector_filters_and_external_visibility_apply_before_fusion(tmp_path):
    service = new_service(tmp_path)
    fake = FakeEmbedder()
    expected = service.create_note(
        "Harbor", "decision", "A harbor maneuver.", project="blue", status="verified",
        tags=["deniz"], pinned=True,
    )
    private = service.create_note("Private", content="harbor hidden", visibility="private")
    old = service.create_note("Old", content="harbor obsolete", status="superseded")
    archived = service.create_note("Archived", content="harbor inactive", directory="archive")
    review = service.create_note("Review", content="harbor review", directory="inbox/review")
    trashed = service.create_note("Deleted", content="harbor trash")
    service.forget(trashed.id, "test")
    changing = service.create_note("Changing", "decision", "harbor external", project="blue",
                                   status="verified", tags=["deniz"], pinned=True)
    service.create_note("Other project", "decision", "harbor other", project="red")
    service.create_note("Other status", "decision", "harbor draft", project="blue")
    service.create_note("Other type", "note", "harbor note", project="blue", status="verified")
    raw = service.store.root / "knowledge" / "external-secret.md"
    raw.write_text("harbor and a fictional secret\n" + "ghp_" + "z" * 36)
    service.index.reconcile([raw.relative_to(service.store.root)])
    service.start_embeddings(lambda: fake)
    try:
        wait_for(lambda: idle(service, 5))
        service.store.update(changing.path, expected_revision=changing.revision, visibility="private")
        filters = {
            "project": "blue", "type": "decision", "status": "verified",
            "tags": ["deniz"], "pinned": True,
        }
        hit = service.search_result("liman", **filters)
        assert hit["mode"] == "local"
        assert [item["id"] for item in hit["hits"]] == [expected.id]
        ids = {hit["id"] for hit in service.search("liman")}
        excluded = (private, old, archived, review, trashed, changing)
        assert ids.isdisjoint(note.id for note in excluded)
        assert all("fictional secret" not in text for batch in fake.batches for text in batch)
        assert service.search("harbor", status="superseded") == []
        with closing(service.index._connect()) as db:
            stored = {row[0] for row in db.execute("SELECT note_id FROM embedding_chunks")}
            assert stored.isdisjoint(note.id for note in excluded if note is not changing)
        service.index.reconcile([changing.path])
        wait_for(lambda: idle(service, 4))
        with closing(service.index._connect()) as db:
            assert db.execute(
                "SELECT 1 FROM embedding_chunks WHERE note_id = ?", (changing.id,)
            ).fetchone() is None
    finally:
        service.stop_embeddings()


def test_runtime_embedding_failure_falls_back_to_fts(tmp_path):
    service = new_service(tmp_path)
    note = service.create_note("Harbor")

    class FailingQuery(FakeEmbedder):
        failed = False

        def embed(self, texts):
            if texts == ["harbor"] and not self.failed:
                self.failed = True
                raise RuntimeError("inference failed")
            return super().embed(texts)

    service.start_embeddings(FailingQuery)
    try:
        wait_for(lambda: idle(service, 1))
        result = service.search_result("harbor")
        assert result["mode"] == "basic"
        assert result["hits"][0]["id"] == note.id
        status = service.search_status()
        assert status["embedding"] == "ready"
        assert status["index"]["last_error"] == "RuntimeError: inference failed"
        assert service.search_result("harbor")["mode"] == "local"
        service.create_note("Another harbor")
        wait_for(lambda: idle(service, 2))
    finally:
        service.stop_embeddings()


def test_worker_recovers_from_lock_and_model_load_retry(tmp_path, monkeypatch):
    service = new_service(tmp_path)
    note = service.create_note("Harbor")
    attempts = []
    locked = Event()
    original_batch = Embeddings._batch

    def load():
        attempts.append(True)
        if len(attempts) == 1:
            raise RuntimeError("temporary model load failure")
        return FakeEmbedder()

    def batch(worker, *args):
        if not locked.is_set():
            locked.set()
            raise sqlite3.OperationalError("database is locked")
        return original_batch(worker, *args)

    monkeypatch.setattr(Embeddings, "_batch", batch)
    service.start_embeddings(load)
    try:
        assert locked.wait(3)
        assert service.search_result("harbor")["mode"] == "basic"
        wait_for(lambda: idle(service, 1))
        assert len(attempts) == 2
        assert service.search_status()["index"]["last_error"] == "OperationalError: database is locked"
        result = service.search_result("liman")
        assert result["mode"] == "local"
        assert result["hits"][0]["id"] == note.id
    finally:
        service.stop_embeddings()


def test_stale_newest_rows_do_not_starve_current_notes(tmp_path):
    service = new_service(tmp_path)
    older = [service.create_note(f"Older {number}", content="harbor") for number in range(2)]
    stale = [service.create_note(f"Stale {number}") for number in range(40)]
    for record in stale:
        (service.store.root / record.path).unlink()
    service.start_embeddings(FakeEmbedder)
    try:
        wait_for(lambda: service.search_status()["embedding"] == "ready")
        status = service.search_status()["index"]
        assert status["notes_indexed"] == 2
        assert status["queue_length"] == 40
        assert {hit["id"] for hit in service.search("liman")} == {note.id for note in older}
    finally:
        service.stop_embeddings()


def test_unfiltered_visibility_fixtures_in_basic_and_local(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "eval_search.py"
    evaluation = runpy.run_path(str(script))
    queries = json.loads((evaluation["FIXTURES"] / "queries.json").read_text())
    cases = [item for item in queries if item.get("excluded")]
    assert sum(bool(item["relevant"]) for item in cases) >= 6
    assert all(not item.get("filters") for item in cases)
    excluded = evaluation["seed"](tmp_path / "data")
    service = new_service(tmp_path)
    evaluate = evaluation["evaluate"]
    assert evaluate(service, cases, excluded, "basic", verbose=False)["All"] == (1, 1, 1)
    service.start_embeddings(FakeEmbedder)
    try:
        wait_for(lambda: service.search_status()["embedding"] == "ready")
        assert evaluate(service, cases, excluded, "local", verbose=False)["All"] == (1, 1, 1)
        original = service.search_result

        def leaking_search(*args, **filters):
            result = original(*args, **filters)
            result["hits"].append({"id": "crank-trash"})
            return result

        service.search_result = leaking_search
        with pytest.raises(RuntimeError, match="Search visibility failed"):
            evaluate(service, cases, excluded, "local", verbose=False)
    finally:
        service.stop_embeddings()


def test_turkish_suffixes_expand_after_exact_matches(tmp_path):
    service = new_service(tmp_path, search_mode="basic")
    inflected = service.create_note("Gözlem", content="Ölçümlerde ışık şiddeti kaydedildi.")
    assert service.index.search_ranked("ölçümlerden", expand_terms=False)[1] == []
    assert [hit["id"] for hit in service.search("ölçümlerden")] == [inflected.id]
    exact = service.create_note("Ölçümlerden")
    assert [hit["id"] for hit in service.search("ölçümlerden")] == [exact.id, inflected.id]


@pytest.mark.parametrize(("query", "literal"), [
    ('"harbor" * (', "harbor"),
    ('NEAR(harbor "chart", 3)', "near harbor chart 3"),
    ('title:harbor OR body:chart', "title harbor or body chart"),
    ('harbor" OR *', "harbor or"),
    ("harbor'); DROP TABLE notes; --", "harbor drop table notes"),
    ("**)))", "###"),
])
def test_fts_special_characters_are_treated_as_literal_terms(tmp_path, query, literal):
    service = new_service(tmp_path, search_mode="basic")
    note = service.create_note("Harbor chart")
    service.create_note("Unrelated observation")
    assert service.search(query) == service.search(literal)
    assert [hit["id"] for hit in service.search("harbor")] == [note.id]


def test_vector_ranking_uses_best_chunk_and_returns_each_note_once(tmp_path):
    service = new_service(tmp_path)
    best = service.create_note(
        "Multi section", content="## Strong\n\nnear marker\n\n## Weak\n\nfar marker",
    )
    runner_up = service.create_note("Middle section", content="moderate marker")

    class Distances(FakeEmbedder):
        def embed(self, texts):
            return [
                struct.pack("<ff", *(
                    (0.6, 0.8) if "moderate" in text else
                    (-1, 0) if "far" in text else (1, 0)
                ))
                for text in texts
            ]

    service.start_embeddings(Distances)
    try:
        wait_for(lambda: idle(service, 2))
        result = service.search_result("liman", limit=2)
        assert result["mode"] == "local"
        assert [hit["id"] for hit in result["hits"]] == [best.id, runner_up.id]
    finally:
        service.stop_embeddings()


def test_batch_reuses_unchanged_sections_and_rebuilds_for_new_model(tmp_path):
    service = new_service(tmp_path)
    fake = FakeEmbedder()
    note = service.create_note("Harbor", content="## One\n\nfirst\n\n## Two\n\nsecond")
    service.start_embeddings(lambda: fake)
    try:
        wait_for(lambda: idle(service, 1))
        assert len(fake.batches[0]) == 2
        service.update_note(
            note.id, expected_revision=note.revision,
            content="## One\n\nfirst\n\n## Two\n\nupdated",
        )
        wait_for(lambda: idle(service, 1))
        assert fake.batches[-1] == ("Harbor\nTwo\n\nupdated",)
    finally:
        service.stop_embeddings()

    in_batch, release = Event(), Event()

    class ChangedModel(FakeEmbedder):
        version = "2"

        def embed(self, texts):
            in_batch.set()
            assert release.wait(5)
            return super().embed(texts)

    second = ChangedModel()
    service.start_embeddings(lambda: second)
    try:
        assert in_batch.wait(4)
        assert service.search_status()["embedding"] == "loading"
        result = service.search_result("harbor")
        assert result["mode"] == "basic"
        assert [hit["id"] for hit in result["hits"]] == [note.id]
        release.set()
        wait_for(lambda: idle(service, 1))
        assert len(second.batches[0]) == 2
        assert service.search_status()["index"]["version"] == "2"
        assert service.search_result("liman")["mode"] == "local"
    finally:
        release.set()
        service.stop_embeddings()

    service.index.path.unlink()
    recovered = Service(service.config, agent=True)
    assert recovered.search_result("updated")["hits"][0]["id"] == note.id
    recovered.start_embeddings(lambda: second)
    try:
        wait_for(lambda: idle(recovered, 1))
        assert [hit["id"] for hit in recovered.search("liman")] == [note.id]
    finally:
        recovered.stop_embeddings()


@pytest.mark.parametrize("removal", ["forget", "private", "superseded"])
def test_chunks_are_replaced_after_edit_rename_and_removal(tmp_path, removal):
    service = new_service(tmp_path)
    note = service.create_note("Draft decision", content="harbor")

    def stored_chunks():
        with closing(service.index._connect()) as db:
            return [tuple(row) for row in db.execute(
                "SELECT path, digest, vector FROM embedding_chunks WHERE note_id = ?", (note.id,)
            )]

    service.start_embeddings(FakeEmbedder)
    try:
        wait_for(lambda: idle(service, 1))
        original = stored_chunks()
        assert len(original) == 1 and original[0][2] == struct.pack("<ff", 1, 0)
        edited = service.update_note(note.id, expected_revision=note.revision, content="canyon")
        wait_for(lambda: idle(service, 1))
        updated = stored_chunks()
        assert len(updated) == 1
        assert updated[0][1] != original[0][1]
        assert updated[0][2] == struct.pack("<ff", 0, 1)
        renamed = service.store.rename(edited.path, "renamed.md", expected_revision=edited.revision)
        service.index.reconcile([edited.path, renamed.path])
        wait_for(lambda: idle(service, 1))
        assert stored_chunks() == [(renamed.path.as_posix(), *updated[0][1:])]
        if removal == "forget":
            service.forget(note.id, "test")
        else:
            fields = {"visibility": removal} if removal == "private" else {"status": removal}
            service.update_note(note.id, expected_revision=renamed.revision, **fields)
        wait_for(lambda: idle(service, 0))
        assert stored_chunks() == []
        assert service.search_result("liman") == {"mode": "local", "hits": []}
    finally:
        service.stop_embeddings()


def test_search_and_write_while_embedding_is_blocked(tmp_path):
    service = new_service(tmp_path)
    service.create_note("Harbor")
    in_batch, unblocked = Event(), Event()

    class BlockedModel(FakeEmbedder):
        def embed(self, texts):
            in_batch.set()
            assert unblocked.wait(5)
            return super().embed(texts)

    service.start_embeddings(BlockedModel)
    try:
        assert in_batch.wait(4)
        note = service.create_note("Second harbor")
        result = service.search_result("harbor")
        assert result["mode"] == "basic"
        assert note.id in {hit["id"] for hit in result["hits"]}
        unblocked.set()
        wait_for(lambda: idle(service, 2))
    finally:
        unblocked.set()
        service.stop_embeddings()


def test_search_config_resolves_cache_and_rejects_data_root(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        'data_root = "vault"\nstate_dir = "state"\n[search]\nmode = "basic"\ncache_dir = "cache"'
    )
    assert load_config(config).model_cache_dir == tmp_path / "cache"
    assert load_config(config).search_mode == "basic"
    config.write_text(config.read_text().replace('"cache"', '"vault/cache"'))

    with pytest.raises(ValueError, match="outside the data root"):
        load_config(config)


def test_relative_cache_override_is_based_on_working_directory(tmp_path, monkeypatch):
    config = tmp_path / "settings" / "config.toml"
    config.parent.mkdir()
    config.write_text('data_root = "vault"\nstate_dir = "state"\n[search]\ncache_dir = "cache"')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LORE_MODEL_CACHE_DIR", raising=False)
    assert load_config(config).model_cache_dir == config.parent / "cache"
    monkeypatch.setenv("LORE_MODEL_CACHE_DIR", "another-cache")
    assert load_config(config).model_cache_dir == tmp_path / "another-cache"


def test_fastembed_handles_missing_model_directory(tmp_path, monkeypatch):
    class Backend:
        embedding_size = 2

        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr("fastembed.TextEmbedding", Backend)
    model = FastEmbedder(tmp_path)
    assert model.version == f"{MODEL}:{version('fastembed')}"
    assert model.count("ölçüm") >= len("ölçüm")
    assert model.dimension == 2


def test_fastembed_serializes_underlying_inference(tmp_path, monkeypatch):
    entered, second_entered, release, second_submitted = (Event() for _ in range(4))

    class Vector:
        def astype(self, *args, **kwargs):
            return self

        def tobytes(self):
            return struct.pack("<ff", 1, 0)

    class Backend:
        embedding_size = 2

        def __init__(self, *args, **kwargs):
            pass

        def embed(self, texts, *, batch_size):
            if texts == ["first"]:
                entered.set()
                assert release.wait(3)
            else:
                second_entered.set()
            yield Vector()

    monkeypatch.setattr("fastembed.TextEmbedding", Backend)
    model = FastEmbedder(tmp_path)

    def second():
        second_submitted.set()
        return model.embed(["second"])

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_job = executor.submit(model.embed, ["first"])
        assert entered.wait(2)
        second_job = executor.submit(second)
        try:
            assert second_submitted.wait(2)
            assert not second_entered.wait(0.2)
        finally:
            release.set()
        assert first_job.result(timeout=2) == second_job.result(timeout=2)
        assert second_entered.is_set()


@pytest.mark.real_model
def test_real_model_quality():
    script = Path(__file__).resolve().parents[1] / "scripts" / "eval_search.py"
    subprocess.run([sys.executable, str(script)], check=True)
