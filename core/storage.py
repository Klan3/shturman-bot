"""SQLite-хранилище без внешних зависимостей.

Запросы выполняются в отдельном потоке (asyncio.to_thread) под блокировкой и не
блокируют бота. Ответы сохраняются после каждого шага, а состояние диалога — в
таблице sessions, поэтому перезапуск бота ничего не теряет.

Пользователь определяется парой «мессенджер + id в нём» (tg / max). Всё личное —
имя, телефон, почта — необязательно: бот работает и без этого. Данные для
титульного листа (авторы, класс, консультант, школа) хранятся у проекта и
спрашиваются только в конце, перед скачиванием Word.
"""
from __future__ import annotations

import asyncio
import functools
import json
import re
import secrets
import sqlite3
import threading
from pathlib import Path

from .steps import STEP_KEYS

MAX_TEAM = 3
ROLES = frozenset({"student", "consultant"})
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LEN = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    platform      TEXT NOT NULL,                 -- tg | max
    ext_id        TEXT NOT NULL,                 -- id пользователя в мессенджере
    display_name  TEXT,                          -- имя из профиля мессенджера
    name          TEXT,                          -- как обращаться (по желанию)
    phone         TEXT,                          -- по желанию
    email         TEXT,                          -- по желанию
    role          TEXT,                          -- student | consultant | NULL
    contact_asked INTEGER NOT NULL DEFAULT 0,    -- предлагали ли оставить контакт
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (platform, ext_id)
);
CREATE TABLE IF NOT EXISTS sessions (
    user_id     INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    state       TEXT,
    data        TEXT NOT NULL DEFAULT '{}',
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS projects (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title           TEXT NOT NULL DEFAULT '',
    format          TEXT NOT NULL,
    mode            TEXT NOT NULL,                   -- idea | decompose
    answers         TEXT NOT NULL DEFAULT '{}',      -- {step: {"text": ..., "source": "student|suggested"}}
    suggestions     TEXT NOT NULL DEFAULT '{}',
    override        TEXT NOT NULL DEFAULT '{}',      -- {"ai": {...}, "tasks": [...]}
    title_page      TEXT NOT NULL DEFAULT '{}',      -- {"authors": [...], "grade", "consultant", "school", "done"}
    share_code      TEXT,                            -- 6-значный код для передачи проекта консультанту
    consultant_note TEXT NOT NULL DEFAULT '',        -- заметка консультанта для команды
    created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner_id);
CREATE TABLE IF NOT EXISTS consultant_projects (
    consultant_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    project_id    INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    added_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (consultant_id, project_id)
);
CREATE INDEX IF NOT EXISTS idx_consultant_projects_cid ON consultant_projects(consultant_id);
CREATE TABLE IF NOT EXISTS feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    text        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

_JSON_FIELDS = ("answers", "suggestions", "override", "title_page")


def _threaded(fn):
    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        def run():
            with self._lock:
                return fn(self, *args, **kwargs)
        return await asyncio.to_thread(run)
    return wrapper


def has_contact(user: dict | None) -> bool:
    return bool(user and (user.get("phone") or user.get("email")))


class Storage:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._lock = threading.Lock()

    # ---------- служебное ----------

    def _ensure_column(self, table: str, column: str, ddl: str) -> None:
        cols = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    @_threaded
    def init(self) -> None:
        self._conn.executescript(SCHEMA)
        self._ensure_column("users", "role", "TEXT")
        self._ensure_column("projects", "share_code", "TEXT")
        self._ensure_column("projects", "consultant_note", "TEXT NOT NULL DEFAULT ''")
        self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_share_code ON projects(share_code)")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _one(self, sql: str, params=()) -> dict | None:
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, params=()) -> list[dict]:
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    @staticmethod
    def _parse(row: dict | None) -> dict | None:
        if row:
            for f in _JSON_FIELDS:
                row[f] = json.loads(row.get(f) or "{}")
        return row

    def _set(self, pid: int, field: str, value) -> None:
        if field in _JSON_FIELDS:
            value = json.dumps(value, ensure_ascii=False)
        self._conn.execute(f"UPDATE projects SET {field} = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                           (value, pid))
        self._conn.commit()

    # ---------- пользователи ----------

    @_threaded
    def ensure_user(self, platform: str, ext_id: str | int, display_name: str | None = None) -> dict:
        self._conn.execute(
            "INSERT INTO users (platform, ext_id, display_name) VALUES (?, ?, ?) "
            "ON CONFLICT(platform, ext_id) DO UPDATE SET display_name = COALESCE(excluded.display_name, display_name)",
            (platform, str(ext_id), display_name))
        self._conn.commit()
        return self._one("SELECT * FROM users WHERE platform = ? AND ext_id = ?", (platform, str(ext_id)))

    @_threaded
    def get_user(self, uid: int) -> dict | None:
        return self._one("SELECT * FROM users WHERE id = ?", (uid,))

    @_threaded
    def find_user(self, platform: str, ext_id: str | int) -> dict | None:
        return self._one("SELECT * FROM users WHERE platform = ? AND ext_id = ?", (platform, str(ext_id)))

    @_threaded
    def update_user(self, uid: int, **fields) -> None:
        """name / phone / email / contact_asked / role; None стирает значение."""
        allowed = {"name", "phone", "email", "contact_asked", "role"}
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(key)
            if key == "role" and value is not None and value not in ROLES:
                raise ValueError(f"role={value!r}")
            self._conn.execute(f"UPDATE users SET {key} = ? WHERE id = ?", (value, uid))
        self._conn.commit()

    @_threaded
    def erase_personal(self, uid: int) -> None:
        """Стереть имя, телефон, почту и данные титульных листов пользователя."""
        self._conn.execute("UPDATE users SET name = NULL, phone = NULL, email = NULL WHERE id = ?", (uid,))
        self._conn.execute("UPDATE projects SET title_page = '{}' WHERE owner_id = ?", (uid,))
        self._conn.commit()

    # ---------- состояние диалога ----------

    @_threaded
    def get_session(self, uid: int) -> tuple[str | None, dict]:
        row = self._one("SELECT state, data FROM sessions WHERE user_id = ?", (uid,))
        return (row["state"], json.loads(row["data"] or "{}")) if row else (None, {})

    @_threaded
    def set_session(self, uid: int, state: str | None, data: dict | None = None) -> None:
        self._conn.execute(
            "INSERT INTO sessions (user_id, state, data) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET state = excluded.state, data = excluded.data, "
            "updated_at = CURRENT_TIMESTAMP",
            (uid, state, json.dumps(data or {}, ensure_ascii=False)))
        self._conn.commit()

    # ---------- проекты ----------

    @_threaded
    def create_project(self, owner_id: int, title: str, fmt: str, mode: str) -> int:
        cur = self._conn.execute("INSERT INTO projects (owner_id, title, format, mode) VALUES (?, ?, ?, ?)",
                                 (owner_id, title, fmt, mode))
        self._conn.commit()
        return cur.lastrowid

    @_threaded
    def get_project(self, pid: int) -> dict | None:
        return self._parse(self._one("SELECT * FROM projects WHERE id = ?", (pid,)))

    @_threaded
    def user_projects(self, uid: int) -> list[dict]:
        rows = self._all("SELECT * FROM projects WHERE owner_id = ? ORDER BY updated_at DESC, id DESC", (uid,))
        return [self._parse(r) for r in rows]

    @_threaded
    def rename_project(self, pid: int, title: str) -> None:
        self._set(pid, "title", title)

    @_threaded
    def delete_project(self, pid: int) -> None:
        self._conn.execute("DELETE FROM projects WHERE id = ?", (pid,))
        self._conn.commit()

    @_threaded
    def save_answer(self, pid: int, key: str, text: str, source: str = "student") -> None:
        row = self._one("SELECT answers FROM projects WHERE id = ?", (pid,))
        if not row:
            return
        answers = json.loads(row["answers"] or "{}")
        answers[key] = {"text": text, "source": source}
        self._set(pid, "answers", answers)

    @_threaded
    def set_suggestions(self, pid: int, suggestions: dict) -> None:
        self._set(pid, "suggestions", suggestions)

    @_threaded
    def update_override(self, pid: int, **fields) -> None:
        """fields: ai=dict|None, tasks=list|None; None удаляет ключ."""
        row = self._one("SELECT override FROM projects WHERE id = ?", (pid,))
        if not row:
            return
        override = json.loads(row["override"] or "{}")
        for k, v in fields.items():
            if v is None:
                override.pop(k, None)
            else:
                override[k] = v
        self._set(pid, "override", override)

    @_threaded
    def update_title_page(self, pid: int, **fields) -> None:
        """authors=list, grade=str, consultant=str, school=str, done=bool; None удаляет поле."""
        row = self._one("SELECT title_page FROM projects WHERE id = ?", (pid,))
        if not row:
            return
        page = json.loads(row["title_page"] or "{}")
        for k, v in fields.items():
            if v is None:
                page.pop(k, None)
            else:
                page[k] = v[:MAX_TEAM] if k == "authors" else v
        self._set(pid, "title_page", page)

    # ---------- передача проекта консультанту и заметки ----------

    @_threaded
    def ensure_share_code(self, pid: int, force_new: bool = False) -> str | None:
        """Возвращает 6-значный код проекта; при force_new перевыпускает код и отвязывает старый доступ."""
        row = self._one("SELECT share_code FROM projects WHERE id = ?", (pid,))
        if not row:
            return None
        if row.get("share_code") and not force_new:
            return row["share_code"]
        for _ in range(50):
            code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LEN))
            if not (any(ch.isalpha() for ch in code) and any(ch.isdigit() for ch in code)):
                continue
            if code == row.get("share_code"):
                continue
            exists = self._one("SELECT 1 FROM projects WHERE share_code = ?", (code,))
            if not exists:
                self._conn.execute("UPDATE projects SET share_code = ? WHERE id = ?", (code, pid))
                if force_new:
                    self._conn.execute("DELETE FROM consultant_projects WHERE project_id = ?", (pid,))
                self._conn.commit()
                return code
        raise RuntimeError("Не удалось сгенерировать уникальный код проекта")

    @_threaded
    def find_project_by_code(self, code: str) -> dict | None:
        clean = re.sub(r"[^A-Za-z0-9]", "", (code or "")).upper()
        if not clean:
            return None
        return self._parse(self._one("SELECT * FROM projects WHERE share_code = ?", (clean,)))

    @_threaded
    def link_consultant_project(self, consultant_id: int, project_id: int) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO consultant_projects (consultant_id, project_id) VALUES (?, ?)",
            (consultant_id, project_id),
        )
        self._conn.commit()

    @_threaded
    def unlink_consultant_project(self, consultant_id: int, project_id: int) -> None:
        self._conn.execute(
            "DELETE FROM consultant_projects WHERE consultant_id = ? AND project_id = ?",
            (consultant_id, project_id),
        )
        self._conn.commit()

    @_threaded
    def is_consultant_linked(self, consultant_id: int, project_id: int) -> bool:
        return bool(self._one(
            "SELECT 1 FROM consultant_projects WHERE consultant_id = ? AND project_id = ?",
            (consultant_id, project_id),
        ))

    @_threaded
    def consultant_projects(self, consultant_id: int) -> list[dict]:
        """Проекты команд, открытые по коду, и проекты, начатые самим консультантом на встрече."""
        shared_rows = self._all(
            "SELECT p.*, 1 AS is_shared, cp.added_at AS sort_ts FROM projects p "
            "JOIN consultant_projects cp ON cp.project_id = p.id "
            "WHERE cp.consultant_id = ? AND p.owner_id != ? "
            "ORDER BY cp.added_at DESC, p.updated_at DESC",
            (consultant_id, consultant_id),
        )
        own_rows = self._all(
            "SELECT p.*, 0 AS is_shared, p.updated_at AS sort_ts FROM projects p "
            "WHERE p.owner_id = ? ORDER BY p.updated_at DESC, p.id DESC",
            (consultant_id,),
        )
        out: list[dict] = []
        seen: set[int] = set()
        for row in shared_rows + own_rows:
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            row["is_shared"] = bool(row.get("is_shared"))
            row.pop("sort_ts", None)
            out.append(self._parse(row))
        return out

    @_threaded
    def update_consultant_note(self, pid: int, note: str) -> None:
        self._set(pid, "consultant_note", (note or "").strip()[:1000])

    # ---------- отзывы и статистика для тестирования ----------

    @_threaded
    def add_feedback(self, uid: int, text: str) -> None:
        self._conn.execute("INSERT INTO feedback (user_id, text) VALUES (?, ?)", (uid, text))
        self._conn.commit()

    @_threaded
    def feedback(self, limit: int = 10) -> list[dict]:
        return self._all("SELECT f.*, u.name, u.display_name, u.platform, u.phone, u.email FROM feedback f "
                         "JOIN users u ON u.id = f.user_id ORDER BY f.id DESC LIMIT ?", (limit,))

    @_threaded
    def stats(self) -> dict:
        def one(sql: str) -> int:
            return self._conn.execute(sql).fetchone()[0]
        done = 0
        rows = self._conn.execute("SELECT answers FROM projects").fetchall()
        for (raw,) in rows:
            answers = json.loads(raw or "{}")
            if all((answers.get(k) or {}).get("text") for k in STEP_KEYS):
                done += 1
        return {
            "users": one("SELECT COUNT(*) FROM users"),
            "tg": one("SELECT COUNT(*) FROM users WHERE platform = 'tg'"),
            "max": one("SELECT COUNT(*) FROM users WHERE platform = 'max'"),
            "with_contact": one("SELECT COUNT(*) FROM users WHERE phone IS NOT NULL OR email IS NOT NULL"),
            "projects": len(rows),
            "completed": done,
            "feedback": one("SELECT COUNT(*) FROM feedback"),
        }
