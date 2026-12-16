"""Reconcile files after a quiet period using watchdog filesystem events."""

from pathlib import Path
from threading import Condition, Event, Thread
from time import monotonic

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .index import Index


class Watcher(FileSystemEventHandler):
    def __init__(self, index: Index, *, debounce: float = 0.2, after_reconcile=None):
        self.index = index
        self.after_reconcile = after_reconcile
        self.debounce = debounce
        self._condition = Condition()
        self._pending: set[Path] = set()
        self._deadline = 0.0
        self._running = False
        self._observer = None
        self._worker = None
        self.initial_reconcile = Event()
        self.last_error: Exception | None = None
        self.warnings: list[str] = []

    @property
    def running(self) -> bool:
        return self._running and self._observer.is_alive() and self._worker.is_alive()

    def reconcile(self) -> None:
        self.warnings = self.index.reconcile()
        if self.after_reconcile is not None:
            self.after_reconcile()

    def start(self, *, background: bool = False) -> None:
        if self._running:
            return
        self._observer = Observer()
        self._observer.schedule(self, str(self.index.store.root), recursive=True)
        self._running = True
        self.initial_reconcile.clear()
        self._worker = Thread(
            target=self._run, args=(background,), name="lore-reconcile", daemon=True,
        )
        try:
            self._observer.start()
            self._worker.start()
            if not background:
                self.reconcile()
                self.initial_reconcile.set()
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        if not self._running:
            return
        self._observer.stop()
        if self._observer.ident is not None:
            self._observer.join()
        with self._condition:
            self._running = False
            self._condition.notify()
        if self._worker.ident is not None:
            self._worker.join()

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in {"created", "modified", "deleted", "moved"}:
            return
        if event.is_directory and event.event_type == "modified":
            return
        paths = set()
        for name in (event.src_path, event.dest_path):
            if not name:
                continue
            path = Path(name)
            root = self.index.store.root
            if path != root and path.is_relative_to(root):
                relative = path.relative_to(root)
                if event.is_directory or relative.suffix.lower() == ".md":
                    paths.add(relative)
        if paths:
            with self._condition:
                self._pending.update(paths)
                self._deadline = monotonic() + self.debounce
                self._condition.notify()

    def _run(self, background: bool) -> None:
        if background:
            try:
                self.reconcile()
            except Exception as error:  # noqa: BLE001
                self.last_error = error
            finally:
                self.initial_reconcile.set()
        while True:
            with self._condition:
                while self._running and not self._pending:
                    self._condition.wait()
                remaining = self._deadline - monotonic()
                if self._running and remaining > 0:
                    self._condition.wait(remaining)
                    continue
                if not self._pending:
                    return
                paths, self._pending = self._pending, set()
            try:
                self.warnings = self.index.reconcile(paths)
                if self.after_reconcile is not None:
                    self.after_reconcile(paths)
                self.last_error = None
            except Exception as error:  # noqa: BLE001
                self.last_error = error
