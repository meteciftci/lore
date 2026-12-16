"""Read models for the panel, separate from the agent's search projection."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock

import yaml

from .context import PINNED_HEADING, fit_pinned, pinned_cap
from .index import Index, _context_fields, _date_bound, _excerpt, _signature, fold
from .records import WIKILINK, parse, timestamp, wiki_parts
from .service import trash_digest
from .store import NoteTooLargeError

_LIMIT = 50
_PROJECT_PROJECTION_VERSION = 1
_OPEN_TASK = "kind = 'task' AND status <> 'superseded' AND task_count > 0"
_CHECKBOX = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+)$", re.MULTILINE)
_FOLDER_TYPES = {"daily": "daily", "people": "person", "knowledge": "knowledge"}
_PROJECT_FOLDERS = {"decisions": "decision", "sessions": "session"}
_PROJECT_FILES = {"overview.md": "summary", "tasks.md": "task"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_creations (
    id TEXT PRIMARY KEY, created TEXT NOT NULL, is_update INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS wiki_links (
    path TEXT NOT NULL, target TEXT NOT NULL, PRIMARY KEY (path, target)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS wiki_links_target ON wiki_links(target);
CREATE TABLE IF NOT EXISTS folders (path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY, id TEXT, title TEXT, project TEXT NOT NULL, type TEXT,
    kind TEXT, status TEXT, visibility TEXT, pinned INTEGER, source TEXT,
    successor TEXT, tags TEXT, updated TEXT, parent TEXT, area TEXT, snippet TEXT,
    chars INTEGER, task_count INTEGER, checklist INTEGER, mtime INTEGER, ctime INTEGER, size INTEGER, revision TEXT
);
CREATE TRIGGER IF NOT EXISTS files_delete_links AFTER DELETE ON files BEGIN
    DELETE FROM wiki_links WHERE path = old.path;
END;
CREATE INDEX IF NOT EXISTS files_ids ON files(id);
CREATE INDEX IF NOT EXISTS files_recent ON files(area, updated DESC, path);
CREATE INDEX IF NOT EXISTS files_status_recent ON files(area, status, updated DESC, path);
CREATE INDEX IF NOT EXISTS files_project ON files(area, project, kind, updated DESC);
CREATE INDEX IF NOT EXISTS files_kind ON files(area, kind, updated DESC);
CREATE INDEX IF NOT EXISTS files_parent ON files(parent, path);
CREATE INDEX IF NOT EXISTS files_private ON files(visibility, area, updated DESC);
CREATE INDEX IF NOT EXISTS files_pinned ON files(area, pinned, updated DESC);
"""


def _text(metadata, key):
    value = metadata.get(key)
    return value if isinstance(value, str) else ""


class PanelData:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.path = service.config.state_dir / "panel-index.sqlite3"
        self.last_error = None
        self.last_sync = None
        self.reconcile_lock = RLock()

    @property
    def config(self):
        # The settings route replaces the service config; always read the live one.
        return self.service.config

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # This projection includes private metadata. Private bodies stay in the vault.
        if not self.path.exists():
            self.path.touch(mode=0o600, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            migrated_links = not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='wiki_links'"
            ).fetchone()
            if migrated_links:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("BEGIN IMMEDIATE;" + _SCHEMA + "COMMIT;")
            columns = {row[1] for row in db.execute("PRAGMA table_info(files)")}
            if "revision" not in columns:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    columns = {row[1] for row in db.execute("PRAGMA table_info(files)")}
                    if "revision" not in columns:
                        db.execute("ALTER TABLE files ADD COLUMN revision TEXT")
                        db.execute("UPDATE files SET mtime = 0")
            event_columns = {row[1] for row in db.execute("PRAGMA table_info(agent_creations)")}
            if "is_update" not in event_columns:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    event_columns = {
                        row[1] for row in db.execute("PRAGMA table_info(agent_creations)")
                    }
                    if "is_update" not in event_columns:
                        db.execute(
                            "ALTER TABLE agent_creations "
                            "ADD COLUMN is_update INTEGER NOT NULL DEFAULT 0"
                        )
            if migrated_links:
                with db:
                    db.execute("UPDATE files SET mtime = 0")
            if db.execute("PRAGMA user_version").fetchone()[0] < _PROJECT_PROJECTION_VERSION:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("PRAGMA user_version").fetchone()[0] < _PROJECT_PROJECTION_VERSION:
                        db.execute(
                            "UPDATE files SET ctime = -1 "
                            "WHERE path GLOB 'projects/*/*' OR project <> ''"
                        )
                        db.execute(f"PRAGMA user_version = {_PROJECT_PROJECTION_VERSION}")
        except sqlite3.Error:
            db.close()
            raise
        return db

    def reconcile(self, paths=None):
        with self.reconcile_lock:
            try:
                self._reconcile(paths if self.last_error is None else None)
            except (OSError, sqlite3.Error) as error:
                self.last_error = error
            else:
                self.last_error = None
                self.last_sync = timestamp()

    def _reconcile(self, paths):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for prefix in (None,) if paths is None else sorted(paths):
                if prefix is None:
                    prior = db.execute("SELECT path, mtime, ctime, size FROM files")
                    db.execute("DELETE FROM folders")
                else:
                    name = prefix.as_posix()
                    bounds = (name, name + "/", name + "0")
                    prior = db.execute(
                        "SELECT path, mtime, ctime, size FROM files "
                        "WHERE path = ? OR (path >= ? AND path < ?)",
                        bounds,
                    )
                    db.execute(
                        "DELETE FROM folders WHERE path = ? OR (path >= ? AND path < ?)", bounds
                    )
                old = {row[0]: tuple(row)[1:] for row in prior}
                directories = []
                try:
                    for path in self.store.note_paths(prefix, on_directory=directories.append):
                        name = path.as_posix()
                        previous = old.pop(name, None)
                        try:
                            stat = self.store.note_path(path).stat()
                            if previous == _signature(stat) and paths is None:
                                continue
                            data, stat = self.store.read_bytes(path)
                            self._project(db, path, data, stat)
                        except (OSError, ValueError, yaml.YAMLError):
                            db.execute("DELETE FROM files WHERE path = ?", (name,))
                except (OSError, ValueError):
                    pass
                db.executemany(
                    "INSERT OR IGNORE INTO folders VALUES (?)",
                    ((directory.as_posix(),) for directory in directories),
                )
                db.executemany("DELETE FROM files WHERE path = ?", ((name,) for name in old))

    @staticmethod
    def _project(db, path, data, stat):
        record = parse(data, path)
        meta = record.metadata
        kind, project = _context_fields(record)
        inferred = _FOLDER_TYPES.get(path.parts[0], "note")
        if path.parts[0] == "projects" and len(path.parts) >= 3:
            inferred = (
                _PROJECT_FILES.get(path.name, "note")
                if len(path.parts) == 3
                else _PROJECT_FOLDERS.get(path.parts[2], "note")
            )
        note_type = meta.get("type") or inferred
        kind = note_type if kind in (None, "note") else kind
        area = path.parts[0].lower()
        if area not in {"archive", ".trash"}:
            area = "review" if path.parts[:2] == ("inbox", "review") else "active"
        updated = Index._updated(record, stat.st_mtime_ns)
        event_date = _text(meta, "forgotten_at" if area == ".trash" else "archived_at")
        if area in {"archive", ".trash"} and event_date:
            try:
                updated = _date_bound(event_date)
            except ValueError:
                pass
        matches = _CHECKBOX.findall(record.content) if kind == "task" else []
        task_count = sum(mark == " " for mark, _ in matches) if matches else int(kind == "task")
        parent = path.parent.as_posix() if path.parent != Path(".") else ""
        db.execute("DELETE FROM wiki_links WHERE path = ?", (path.as_posix(),))
        if area != ".trash":
            db.executemany(
                "INSERT OR IGNORE INTO wiki_links VALUES (?, ?)",
                ((path.as_posix(), wiki_parts(match[1])[0])
                 for match in WIKILINK.finditer(record.content)),
            )
        db.execute(
            "INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                path.as_posix(),
                record.id,
                record.title,
                project or "",
                note_type,
                kind,
                meta.get("status", "unverified"),
                record.visibility,
                record.pinned,
                _text(meta, "source"),
                _text(meta, "superseded_by") or _text(meta, "replaced_by"),
                json.dumps(meta.get("tags") or []),
                updated,
                parent,
                area,
                record.content[:160] if record.visibility == "normal" else "",
                len(record.content),
                task_count,
                bool(matches),
                *_signature(stat),
                record.revision,
            ),
        )

    def read_path(self, path, *, limit=None):
        try:
            return self.store.read(path, limit=limit)
        except NoteTooLargeError:
            raise
        except (OSError, ValueError, yaml.YAMLError):
            return None

    def read(self, note_id, path, *, limit=None):
        path = path or self.path_for_id(note_id)
        return self.read_path(path, limit=limit) if path else None

    def path_for_id(self, note_id):
        with closing(self._connect()) as db:
            row = db.execute("SELECT path FROM files WHERE id = ? LIMIT 1", (note_id,)).fetchone()
        return row["path"] if row else None

    def _rows(self, db, rows, *, excerpts=True):
        rows = [dict(row) for row in rows]
        successors = {row["successor"] for row in rows if row["successor"]}
        targets = {}
        if successors:
            encoded = json.dumps(list(successors))
            for target in db.execute(
                "SELECT id, path, title FROM files WHERE id IN (SELECT value FROM json_each(?)) "
                "OR path IN (SELECT value FROM json_each(?))",
                (encoded, encoded),
            ):
                targets[target["id"]] = targets[target["path"]] = dict(target)
        for row in rows:
            row["tags"] = json.loads(row["tags"])
            row["target"] = targets.get(row["successor"])
            if excerpts and row["visibility"] == "private":
                record = self.read_path(row["path"])
                row["snippet"] = record.content[:160] if record else ""
        return rows

    def counts(self):
        with closing(self._connect()) as db:
            groups = {
                row[0]: (row[1], row[2])
                for row in db.execute(
                    "SELECT area, count(*), coalesce(sum(CASE WHEN status <> 'superseded' "
                    "THEN task_count ELSE 0 END), 0) FROM files GROUP BY area"
                )
            }
        return {
            "total": sum(value[0] for key, value in groups.items() if key != ".trash"),
            "active": groups.get("active", (0, 0))[0],
            "tasks": groups.get("active", (0, 0))[1],
            "review": groups.get("review", (0, 0))[0],
            "archive": groups.get("archive", (0, 0))[0],
            "trash": groups.get(".trash", (0, 0))[0],
        }

    def recent(self, *, area="active", limit=_LIMIT, offset=0, excerpts=True, **filters):
        where, params = ["area = ?"], [area]
        for key, value in filters.items():
            if key not in {"project", "kind", "pinned", "parent", "status"}:
                raise ValueError("Unknown record filter.")
            values = value if isinstance(value, tuple) else (value,)
            where.append(f"{key} IN ({','.join('?' for _ in values)})")
            params.extend(values)
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM files WHERE "
                + " AND ".join(where)
                + " ORDER BY updated DESC, path LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
            return self._rows(db, rows, excerpts=excerpts)

    def home_recent(self):
        rows = self.recent(limit=6)
        if len(rows) == 6 and all(row["status"] != "superseded" for row in rows):
            older = self.recent(status="superseded", limit=1)
            if older:
                rows[-1:] = older
        return rows

    def projects(self):
        projects = {
            mapping.name: {
                "name": mapping.name,
                "paths": mapping.paths,
                "tasks": 0,
                "decision": 0,
                "session": 0,
                "notes": 0,
                "review": 0,
            }
            for mapping in self.config.projects
        }
        with closing(self._connect()) as db:
            rows = db.execute(f"""
                SELECT project, kind, area, ({_OPEN_TASK}) AS open_task,
                       count(*) AS n, sum(task_count) AS tasks
                FROM files WHERE area IN ('active', 'review') AND project <> ''
                GROUP BY project, kind, area, open_task
            """)
            for row in rows:
                name, kind, area, open_task, count, tasks = row
                project = projects.setdefault(
                    name,
                    {
                        "name": name,
                        "tasks": 0,
                        "decision": 0,
                        "session": 0,
                        "notes": 0,
                        "review": 0,
                    },
                )
                if area == "review":
                    project["review"] += count
                elif open_task:
                    project["tasks"] += tasks
                else:
                    key = kind if kind in {"decision", "session"} else "notes"
                    project[key] += count
            rows = db.execute("""
                SELECT * FROM (
                    SELECT files.*, row_number() OVER (
                        PARTITION BY project, kind ORDER BY updated DESC, path
                    ) AS position
                    FROM files WHERE area = 'active' AND kind IN ('session', 'summary')
                      AND project <> '' AND status <> 'superseded'
                ) WHERE position = 1
            """)
            for row in self._rows(db, rows):
                projects[row["project"]][row["kind"] + "_record"] = row
                if row["kind"] == "summary":
                    projects[row["project"]]["notes"] -= 1
        return dict(sorted(projects.items()))

    def project_notes(self, project):
        summary = project.get("summary_record")
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM files WHERE area = 'active' AND project = ? "
                f"AND kind NOT IN ('decision', 'session') AND NOT ({_OPEN_TASK}) "
                "AND path <> ? ORDER BY updated DESC, path LIMIT ?",
                (project["name"], summary["path"] if summary else "", _LIMIT),
            )
            return self._rows(db, rows)

    def tree(self, selected):
        tree = {}
        root = {
            "personal": "user",
            "projects": "folder",
            "knowledge": "folder",
            "people": "folder",
            "inbox": "folder",
            "daily": "folder",
            "archive": "folder",
            ".trash": "trash",
        }

        def add(nodes, parts, count, selected_parts):
            if not parts:
                return
            node = nodes.setdefault(parts[0], {"count": 0, "children": {}})
            node["count"] += count
            if selected_parts and selected_parts[0] == parts[0]:
                add(node["children"], parts[1:], count, selected_parts[1:])

        with closing(self._connect()) as db:
            for parent, count in db.execute("SELECT parent, count(*) FROM files GROUP BY parent"):
                add(tree, parent.split("/") if parent else [], count, selected.split("/"))
            for (folder,) in db.execute("SELECT path FROM folders ORDER BY path"):
                add(tree, folder.split("/"), 0, selected.split("/"))
        return {**{name: {"count": 0, "children": {}} for name in root}, **tree}, root

    def folder(self, parent, offset):
        with closing(self._connect()) as db:
            condition, params = ("parent = ?", (parent,)) if parent else ("area <> '.trash'", ())
            rows = db.execute(
                f"SELECT * FROM files WHERE {condition} ORDER BY path LIMIT ? OFFSET ?",
                (*params, _LIMIT + 1, offset),
            )
            return self._rows(db, rows, excerpts=False)

    def pinned(self, project, budget):
        rows = self.recent(pinned=True)
        with closing(self.service.index.context_notes(project, "pinned")) as eligible:
            _, omitted, sizes = fit_pinned(eligible, pinned_cap(budget))
        for row in rows:
            row["tokens"] = (sizes.get(row["path"], row["chars"]) + 2) // 3
        used = (sum(sizes.values()) + (len(PINNED_HEADING) if sizes else 0) + 2) // 3
        return rows, used, omitted

    def agent_saved(self, record, *, updated):
        self.reconcile([record.path])
        now = datetime.now(UTC)
        try:
            with closing(self._connect()) as db, db:
                db.execute(
                    "DELETE FROM agent_creations WHERE created < ?",
                    ((now - timedelta(minutes=5)).isoformat(),),
                )
                db.execute(
                    "INSERT INTO agent_creations (id, created, is_update) VALUES (?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET created=excluded.created, "
                    "is_update=excluded.is_update WHERE excluded.created >= agent_creations.created",
                    (record.id, now.isoformat(), updated),
                )
        except (OSError, sqlite3.Error) as error:
            self.last_error = error

    def latest_agent_save(self):
        since = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT files.*, agent_creations.created AS saved_at, is_update FROM agent_creations "
                "JOIN files USING (id) WHERE agent_creations.created >= ? "
                "AND area = 'active' AND visibility = 'normal' AND (is_update OR status = 'unverified') "
                "ORDER BY agent_creations.created DESC, files.path LIMIT 1",
                (since,),
            ).fetchone()
            return self._rows(db, [row])[0] if row else None

    def trash_snapshot(self):
        with closing(self._connect()) as db:
            rows = list(db.execute(
                "SELECT path,id,revision FROM files WHERE area = '.trash' ORDER BY path"
            ))
        return [Path(row[0]).name for row in rows[:3]], trash_digest(tuple(row) for row in rows)

    def folder_paths(self):
        with closing(self._connect()) as db:
            return [row[0] for row in db.execute(
                "SELECT path FROM folders WHERE path <> '.trash' "
                "AND path NOT GLOB '.trash/*' AND path <> 'archive' "
                "AND path NOT GLOB 'archive/*' AND path <> 'inbox/review' "
                "AND path NOT GLOB 'inbox/review/*' ORDER BY path"
            )]

    def review_destinations(self):
        with closing(self._connect()) as db:
            return ["knowledge", *[
                row[0] for row in db.execute(
                    "SELECT path FROM folders WHERE path GLOB 'projects/*/notes' ORDER BY path"
                )
            ], "people"]

    def inbound(self, target):
        names = (target["title"], target["path"], Path(target["path"]).stem)
        with closing(self._connect()) as db:
            candidates = list(db.execute(
                "SELECT files.path, files.title, wiki_links.target FROM wiki_links "
                "JOIN files USING (path) WHERE wiki_links.target IN (?, ?, ?) "
                "AND files.path <> ? ORDER BY files.path",
                (*names, target["path"]),
            ))
        links = {}
        resolved = {}
        for row in candidates:
            name = row["target"]
            key = (name, Path(row["path"]).parent)
            if key not in resolved:
                resolved[key] = self.link_targets({name}, key[1]).get(name)
            if resolved[key] and resolved[key]["path"] == target["path"]:
                links[row["path"]] = {"path": row["path"], "title": row["title"]}
        return list(links.values())

    def facets(self):
        with closing(self._connect()) as db:
            groups = {}
            for field in ("project", "type", "source", "status"):
                groups[field] = list(
                    db.execute(
                        f"SELECT {field}, count(*) FROM files WHERE area IN ('active','review') "
                        f"GROUP BY {field} ORDER BY {field}"
                    )
                )
            groups["tags"] = list(
                db.execute(
                    "SELECT value, count(*) AS n FROM files, json_each(files.tags) "
                    "WHERE area IN ('active','review') GROUP BY value ORDER BY n DESC, value LIMIT 30"
                )
            )
        return groups

    def search(self, query, *, groups, tags, date_from, date_to, private, limit=_LIMIT):
        where = ["area IN ('active', 'review')"]
        params = []
        for key, values in groups.items():
            if values:
                where.append(f"{key} IN ({','.join('?' for _ in values)})")
                params.extend(values)
        for value, end in ((date_from, False), (date_to, True)):
            if value:
                where.append("updated <= ?" if end else "updated >= ?")
                params.append(_date_bound(value, end=end))
        condition = " AND ".join(where)
        panel_filters = {
            key: values for key, values in groups.items() if values and key in {"project", "status"}
        }
        with closing(self._connect()) as db:
            if groups.get("source") or groups.get("type"):
                panel_filters["path"] = [
                    row[0]
                    for row in db.execute(f"SELECT path FROM files WHERE {condition}", params)
                ]
            result = self.service.search_result(
                query,
                panel_filters=panel_filters,
                tags=tags,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
            )
            hits = result["hits"]
            paths = json.dumps([hit["path"] for hit in hits])
            metadata = self._rows(
                db,
                db.execute(
                    "SELECT * FROM files WHERE path IN (SELECT value FROM json_each(?))",
                    (paths,),
                ),
                excerpts=False,
            )
            by_path = {row["path"]: row for row in metadata if row["visibility"] == "normal"}
            ordered = [
                {**by_path[hit["path"]], "snippet": hit["snippet"]}
                for hit in hits
                if hit["path"] in by_path
            ]
            if private:
                words = re.findall(r"[^\W_]+", fold(query))
                private_hits = []
                for row in db.execute(
                    f"SELECT * FROM files WHERE {condition} AND visibility = 'private' "
                    "ORDER BY updated DESC, path",
                    params,
                ):
                    if not {fold(tag) for tag in tags} <= {
                        fold(tag) for tag in json.loads(row["tags"])
                    }:
                        continue
                    record = self.read_path(row["path"])
                    if record is None:
                        continue
                    haystack = fold("\n".join((record.title, row["path"], record.content)))
                    if all(word in haystack for word in words):
                        private_hits.append(
                            {**dict(row), "snippet": _excerpt(record.content, set(words), ())}
                        )
                    if len(private_hits) == limit:
                        break
                # Keep hybrid ordering for shared results and interleave local file matches.
                private_rows = self._rows(db, private_hits, excerpts=False)
                shared = len(ordered)
                ordered = (
                    [row for pair in zip(ordered, private_rows, strict=False) for row in pair]
                    + ordered[len(private_rows) :]
                    + private_rows[shared:]
                )
        return result["mode"], ordered[:limit]

    def tasks(self, project=None):
        filters = {"project": project} if project is not None else {}
        rows = self.recent(kind="task", excerpts=False, **filters)
        tasks = []
        for row in rows:
            if row["status"] == "superseded" or not row["task_count"]:
                continue
            if row["checklist"]:
                record = self.read_path(row["path"])
                if record:
                    tasks.extend(
                        {**row, "title": title}
                        for mark, title in _CHECKBOX.findall(record.content)
                        if mark == " "
                    )
            else:
                tasks.append(row)
        return tasks

    def project_names(self):
        with closing(self._connect()) as db:
            names = {
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT project FROM files WHERE area IN ('active', 'review') "
                    "AND project <> ''"
                )
            }
        return names | {mapping.name for mapping in self.config.projects}

    def project_count(self):
        return len(self.project_names())

    def inactive(self, area, query):
        with closing(self._connect()) as db:
            db.create_function("fold", 1, fold)
            rows = db.execute(
                "SELECT * FROM files WHERE area = ? AND (? = '' OR "
                "instr(fold(title || ' ' || path), ?) > 0) ORDER BY updated DESC, path LIMIT ?",
                (area, query, fold(query), _LIMIT),
            )
            return self._rows(db, rows)

    def detail(self, path):
        with closing(self._connect()) as db:
            rows = self._rows(
                db, db.execute("SELECT * FROM files WHERE path = ?", (path,)), excerpts=False
            )
        return rows[0] if rows else None

    def kind_count(self, *kinds, project=None):
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT count(*) FROM files WHERE area = 'active' AND "
                "kind IN (SELECT value FROM json_each(?)) AND (? IS NULL OR project = ?)",
                (json.dumps(kinds), project, project),
            ).fetchone()[0]

    def link_targets(self, targets, parent):
        values = json.dumps(sorted(targets))
        with closing(self._connect()) as db:
            rows = list(
                db.execute(
                    "SELECT path, title, status FROM files WHERE area <> '.trash' AND "
                    "(path IN (SELECT value FROM json_each(?)) "
                    "OR title IN (SELECT value FROM json_each(?)))",
                    (values, values),
                )
            )
            stems = sorted({target for target in targets if "/" not in target})
            if stems:
                rows.extend(db.execute(
                    "SELECT path,title,status FROM files WHERE area <> '.trash' AND EXISTS "
                    "(SELECT 1 FROM json_each(?) WHERE files.path = value || '.md' "
                    "OR substr(files.path, -length(value)-4) = '/' || value || '.md')",
                    (json.dumps(stems),),
                ))
        rows = list({row["path"]: row for row in rows}.values())
        result = {}
        for target in targets:
            matches = [row for row in rows if target in {row["path"], row["title"], Path(row["path"]).stem}]
            direct = next((row for row in matches if row["path"] == target), None)
            local = [row for row in matches if Path(row["path"]).parent == parent]
            if direct:
                result[target] = direct
            elif len(local) == 1:
                result[target] = local[0]
            elif len(matches) == 1:
                result[target] = matches[0]
        return result
