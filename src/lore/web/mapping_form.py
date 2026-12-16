"""Carry the selected paths and configuration revision across settings form submissions."""

import hashlib
import hmac
import json
from collections import Counter
from pathlib import Path

from lore.config import ProjectMapping


class MappingForm:
    def __init__(self, secret):
        self.secret = secret

    @staticmethod
    def rows(projects):
        return [(project.name, path) for project in projects for path in project.paths]

    @staticmethod
    def revision(settings):
        resolved = [(project.name, list(map(str, project.paths))) for project in settings.mappings]
        original = [(entry["name"], entry["paths"]) for entry in settings.entries or []]
        payload = (resolved, original)
        return hashlib.sha256(json.dumps(payload).encode()).hexdigest()

    def _signature(self, csrf, payload):
        return hmac.digest(self.secret, f"{csrf}:{payload}".encode(), "sha256").hex()

    def encode(self, csrf, rows, revision):
        payload = json.dumps([revision, [str(path) if path is not None else None for _, path in rows]])
        return self._signature(csrf, payload) + ":" + payload

    def decode(self, csrf, form):
        signature, _, payload = form["mapping_draft"].partition(":")
        if not signature.isascii() or not hmac.compare_digest(
            signature, self._signature(csrf, payload)
        ):
            raise ValueError("Invalid mapping draft.")
        revision, paths = json.loads(payload)
        rows = [(form[f"project_{i}"], Path(path) if path is not None else None)
                for i, path in enumerate(paths)]
        return rows, revision

    def projects(self, rows, saved, picker, validate_name):
        existing = self.rows(saved)
        if rows == existing:
            return saved
        previous_rows = set(existing)
        previous_paths = Counter(path for _, path in existing)
        seen = Counter()
        projects = {}
        for name, path in rows:
            if path is None:
                raise ValueError("Select a folder for each mapping.")
            if (name, path) not in previous_rows:
                name = validate_name(name)
            if not previous_paths[path] and picker.status(path):
                raise ValueError("The selected folder is unavailable.")
            seen[path] += 1
            if seen[path] > max(1, previous_paths[path]):
                raise ValueError("Each folder can only be mapped once.")
            projects.setdefault(name, []).append(path)
        for project in saved:
            if not project.paths:
                projects.setdefault(project.name, [])
        return tuple(ProjectMapping(name, tuple(paths)) for name, paths in projects.items())
