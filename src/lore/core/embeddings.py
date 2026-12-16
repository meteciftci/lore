"""Run the warm embedding model and update the SQLite projection in batches."""

import json
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from functools import lru_cache
from hashlib import sha256
from importlib.metadata import version
from os import process_cpu_count
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Protocol

from .chunks import chunk_note
from .index import _AGENT_VISIBLE, Index

MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
BATCH_SIZE = 32
VERSION = "1"
MODEL_LOAD_DELAYS = (0.25, 0.5)


class Embedder(Protocol):
    provider: str
    model: str
    version: str
    dimension: int
    token_limit: int

    def count(self, text: str) -> int: ...
    def embed(self, texts: Sequence[str]) -> list[bytes]: ...


class FastEmbedder:
    provider = "fastembed"
    model = MODEL
    token_limit = 126  # Leave room for the two special tokens.

    def __init__(self, cache: Path, *, cached_model: Path | None = None):
        from fastembed import TextEmbedding
        from tokenizers import Tokenizer

        cache = cache.resolve()
        threads = min(8, max(1, (process_cpu_count() or 2) // 2))
        if cached_model is not None:
            self._model = TextEmbedding(
                MODEL, cache_dir=str(cache), threads=threads, local_files_only=True,
                specific_model_path=str(cached_model),
            )
        else:
            try:
                self._model = TextEmbedding(
                    MODEL, cache_dir=str(cache), threads=threads, local_files_only=True,
                )
            except ValueError:
                self._model = TextEmbedding(MODEL, cache_dir=str(cache), threads=threads)
        backend = getattr(self._model, "model", None)
        directory = getattr(backend, "_model_dir", None)
        package_version = version("fastembed")
        self.version = f"{MODEL}:{package_version}"
        if directory is not None:
            directory = Path(directory)
            self.version = f"{package_version}:{directory.name}"
        self.dimension = self._model.embedding_size
        tokenizer = getattr(backend, "tokenizer", None)
        self._tokenizer = Tokenizer.from_str(tokenizer.to_str()) if tokenizer is not None else None
        if self._tokenizer is None and directory is not None:
            path = directory / "tokenizer.json"
            if path.is_file():
                self._tokenizer = Tokenizer.from_file(str(path))
        if self._tokenizer is not None:
            self._tokenizer.no_truncation()
            self._tokenizer.no_padding()
        self._embed_lock = Lock()

    def count(self, text: str) -> int:
        if self._tokenizer is None:
            return len(text.encode())
        return len(self._tokenizer.encode(text, add_special_tokens=False).ids)

    def embed(self, texts: Sequence[str]) -> list[bytes]:
        with self._embed_lock:
            return [
                vector.astype("<f4", copy=False).tobytes()
                for vector in self._model.embed(texts, batch_size=BATCH_SIZE)
            ]


@lru_cache(maxsize=1)
def _model(cache: Path) -> FastEmbedder:
    return FastEmbedder(cache)


_MODEL_LOAD = Lock()


def load_embedder(cache: Path) -> FastEmbedder:
    # lru_cache alone can run concurrent misses more than once.
    with _MODEL_LOAD:
        return _model(cache)


def probe_cached_model(cache: Path) -> bool:
    from fastembed import TextEmbedding

    description = next(item for item in TextEmbedding.list_supported_models() if item["model"] == MODEL)
    repository = "models--" + description["sources"]["hf"].replace("/", "--")
    candidates = [
        snapshot
        for entry in cache.iterdir() if entry.name.casefold() == repository.casefold()
        for snapshot in (entry / "snapshots").glob("*")
    ]
    name = MODEL.split("/")[-1]
    candidates.extend((cache / f"fast-{name}", cache / name))
    for candidate in candidates:
        if not (candidate / description["model_file"]).is_file():
            continue
        try:
            model = FastEmbedder(cache, cached_model=candidate)
            if len(model.embed(["Lore"])[0]) == model.dimension * 4:
                return True
        except Exception:  # noqa: BLE001, S112 - another snapshot may still load.
            continue
    return False


def model_key(model: Embedder) -> str:
    return json.dumps([model.provider, model.model, model.version, model.dimension, VERSION])


def load_extension(connection: sqlite3.Connection) -> None:
    import sqlite_vec

    connection.enable_load_extension(True)
    try:
        sqlite_vec.load(connection)
    finally:
        connection.enable_load_extension(False)


_PENDING = f"""
    FROM notes LEFT JOIN embedding_notes AS indexed
      ON indexed.path = notes.path AND indexed.revision = notes.revision
    WHERE {_AGENT_VISIBLE} AND indexed.path IS NULL
"""


class Embeddings:
    def __init__(
        self, index: Index, factory: Callable[[], Embedder], initial_reconcile: Event | None,
    ):
        self.index = index
        self.factory = factory
        self.initial_reconcile = initial_reconcile
        self._state_lock = Lock()
        self._model: Embedder | None = None
        self._state = "loading"
        self._last_error: str | None = None
        self._wake = Event()
        self._stop = Event()
        self._worker = Thread(target=self._run, name="lore-embeddings", daemon=True)

    def start(self) -> None:
        self.index.on_reconcile = self._wake.set
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._worker.join()

    def snapshot(self) -> tuple[str, Embedder | None, str | None]:
        with self._state_lock:
            return self._state, self._model, self._last_error

    def _set_state(self, state: str) -> None:
        with self._state_lock:
            if self._state != "unavailable":
                self._state = state

    def record_error(self, error: Exception) -> None:
        with self._state_lock:
            self._last_error = f"{type(error).__name__}: {error}"

    def status(self, model: Embedder | None, last_error: str | None) -> dict:
        with closing(self.index._connect()) as db:
            metadata = db.execute("SELECT value FROM embedding_model WHERE id = 1").fetchone()
            provider, name, revision, dimension, _ = (
                json.loads(metadata[0]) if metadata else (None, None, None, None, None)
            )
            indexed = db.execute(
                """SELECT count(*) FROM embedding_notes AS indexed JOIN notes USING (path)
                   WHERE indexed.revision = notes.revision"""
            ).fetchone()[0]
            pending = db.execute(f"SELECT count(*) {_PENDING}").fetchone()[0]
        return {
            "provider": model.provider if model else provider,
            "model": model.model if model else name,
            "version": model.version if model else revision,
            "dimension": model.dimension if model else dimension,
            "notes_indexed": indexed,
            "queue_length": pending,
            "last_error": last_error,
        }

    def _load_model(self) -> Embedder | None:
        for delay in (*MODEL_LOAD_DELAYS, None):
            if self._stop.is_set():
                return None
            try:
                return self.factory()
            except Exception as error:  # noqa: BLE001
                self.record_error(error)
                if delay is None:
                    self._set_state("unavailable")
                    return None
                if self._stop.wait(delay):
                    return None
        return None

    def _run(self) -> None:
        model = self._load_model()
        if model is None:
            return
        with self._state_lock:
            self._model = model
        if self.initial_reconcile:
            while not self.initial_reconcile.wait(0.1):
                if self._stop.is_set():
                    return
        key = model_key(model)
        while not self._stop.is_set():
            try:
                with closing(self.index._connect()) as db:
                    load_extension(db)
                    self._drain(db, model, key)
            except Exception as error:  # noqa: BLE001
                self.record_error(error)
                self._stop.wait(1)

    def _drain(self, db: sqlite3.Connection, model: Embedder, key: str) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            self._prepare(db, key)
            if self._batch(db, model, key):
                continue
            self._set_state("ready")
            # Also see changes made by a separate CLI process.
            self._wake.wait(1)

    def _prepare(self, db: sqlite3.Connection, key: str) -> None:
        existing = db.execute("SELECT value FROM embedding_model WHERE id = 1").fetchone()
        if existing and existing[0] == key:
            return
        self._set_state("loading")
        with db:
            db.execute("DELETE FROM embedding_chunks")
            db.execute("DELETE FROM embedding_notes")
            db.execute("INSERT OR REPLACE INTO embedding_model VALUES (1, ?)", (key,))

    def _batch(self, db: sqlite3.Connection, model: Embedder, key: str) -> bool:
        with closing(db.execute(
            f"""SELECT notes.seq, notes.path, notes.id, notes.title, notes.tags, notes.revision,
                       notes.mtime_ns, notes.ctime_ns, notes.size
                {_PENDING} ORDER BY notes.seq DESC""",
        )) as pending:
            rows = []
            for row in pending:
                if self._stop.is_set():
                    return False
                if self.index._current(row):
                    rows.append(row)
                    if len(rows) == BATCH_SIZE:
                        break
        jobs = []
        missing = {}
        for row in rows:
            snapshot = db.execute(
                """SELECT notes_fts.body FROM notes JOIN notes_fts ON notes_fts.rowid = notes.seq
                   WHERE notes.path = ? AND notes.revision = ?""",
                (row["path"], row["revision"]),
            ).fetchone()
            if snapshot is None:
                continue
            cached = dict(db.execute(
                "SELECT digest, vector FROM embedding_chunks WHERE path = ?", (row["path"],)
            ))
            chunks = []
            for chunk in chunk_note(
                row["id"], row["title"], json.loads(row["tags"]), snapshot[0],
                model.count, limit=model.token_limit,
            ):
                digest = sha256(chunk.text.encode()).digest()
                vector = cached.get(digest)
                if vector is None:
                    missing[digest] = chunk.text
                chunks.append((chunk, digest, vector))
            jobs.append((row, chunks))

        vectors = {}
        items = list(missing.items())
        for start in range(0, len(items), BATCH_SIZE):
            if self._stop.is_set():
                return False
            batch = items[start:start + BATCH_SIZE]
            embedded = model.embed([text for _, text in batch])
            for (digest, _), vector in zip(batch, embedded, strict=True):
                if len(vector) != model.dimension * 4:
                    raise ValueError("Unexpected embedding dimension.")
                vectors[digest] = vector
        if not jobs or self._stop.is_set():
            return False
        with db:
            # Acquire the write lock before validating that this batch is still current.
            db.execute("BEGIN IMMEDIATE")
            metadata = db.execute("SELECT value FROM embedding_model WHERE id = 1").fetchone()
            if metadata is None or metadata[0] != key:
                return False
            for row, chunks in jobs:
                path, revision = row["path"], row["revision"]
                if not self.index._current(row) or db.execute(
                    f"SELECT 1 FROM notes WHERE path = ? AND revision = ? AND {_AGENT_VISIBLE}",
                    (path, revision),
                ).fetchone() is None:
                    continue
                db.execute("DELETE FROM embedding_chunks WHERE path = ?", (path,))
                db.executemany(
                    "INSERT INTO embedding_chunks VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        (path, chunk.index, chunk.note_id, json.dumps(chunk.heading), digest,
                         vector if vector is not None else vectors[digest])
                        for chunk, digest, vector in chunks
                    ),
                )
                db.execute("INSERT OR REPLACE INTO embedding_notes VALUES (?, ?)", (path, revision))
        return True
