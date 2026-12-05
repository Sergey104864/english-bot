"""Хранилище слов, прогресса и истории отправок."""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime

from words import WORDS

DB_PATH = os.getenv("DB_PATH", "english.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS words (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word TEXT UNIQUE NOT NULL,
                ipa TEXT DEFAULT '',
                ru TEXT NOT NULL,
                example TEXT DEFAULT '',
                example_ru TEXT DEFAULT '',
                shows INTEGER DEFAULT 0,
                correct INTEGER DEFAULT 0,
                wrong INTEGER DEFAULT 0,
                last_shown TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sent (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                slot TEXT NOT NULL,
                UNIQUE (word_id, day, slot)
            );

            CREATE TABLE IF NOT EXISTS quiz (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word_id INTEGER NOT NULL,
                correct INTEGER NOT NULL,
                day TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS streak (
                day TEXT PRIMARY KEY,
                questions INTEGER DEFAULT 0,
                right INTEGER DEFAULT 0
            );
            """
        )
        conn.commit()

    # миграция для старых баз: колонка с переводом примера
    with connect() as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(words)")]
        if "example_ru" not in columns:
            conn.execute("ALTER TABLE words ADD COLUMN example_ru TEXT DEFAULT ''")
            conn.commit()
    seed()


def seed() -> None:
    """Заполняет словарь при первом запуске."""
    with connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM words").fetchone()[0] > 0:
            return
        now = datetime.now().isoformat(timespec="seconds")
        conn.executemany(
            "INSERT OR IGNORE INTO words (word, ipa, ru, example, example_ru, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(w, ipa, ru, ex, ex_ru, now) for w, ipa, ru, ex, ex_ru in WORDS],
        )
        conn.commit()


def next_word(day: str) -> sqlite3.Row | None:
    """Самое «недоученное» слово, которое сегодня ещё не отправляли."""
    with connect() as conn:
        return conn.execute(
            """
            SELECT * FROM words
            WHERE id NOT IN (SELECT word_id FROM sent WHERE day = ?)
            ORDER BY shows ASC, correct ASC, id ASC
            LIMIT 1
            """,
            (day,),
        ).fetchone()


def mark_sent(word_id: int, day: str, slot: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO sent (word_id, day, slot) VALUES (?, ?, ?)",
            (word_id, day, slot),
        )
        conn.execute("UPDATE words SET shows = shows + 1, last_shown = ? WHERE id = ?", (day, word_id))
        conn.commit()


def slot_sent(day: str, slot: str) -> bool:
    """Проверяет, отправляли ли слово в этот слот (переживает перезапуск)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM sent WHERE day = ? AND slot = ? LIMIT 1", (day, slot)
        ).fetchone()
    return row is not None


def add_word(word: str, ru: str, ipa: str = "", example: str = "", example_ru: str = "") -> bool:
    with connect() as conn:
        try:
            conn.execute(
                "INSERT INTO words (word, ipa, ru, example, example_ru, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    word.lower().strip(), ipa, ru, example, example_ru,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False


def quiz_words(limit: int = 5) -> list[sqlite3.Row]:
    """Слова для теста: сегодняшние, иначе самые повторяемые."""
    today = date.today().isoformat()
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT w.* FROM sent s JOIN words w ON w.id = s.word_id
            WHERE s.day = ?
            """,
            (today,),
        ).fetchall()
        if len(rows) >= 3:
            return list(rows)[:limit]
        return list(
            conn.execute(
                "SELECT * FROM words ORDER BY shows DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        )


def distractors(word_id: int, limit: int = 3) -> list[sqlite3.Row]:
    with connect() as conn:
        return list(
            conn.execute(
                "SELECT * FROM words WHERE id != ? ORDER BY RANDOM() LIMIT ?",
                (word_id, limit),
            ).fetchall()
        )


def save_answer(word_id: int, is_correct: bool) -> None:
    today = date.today().isoformat()
    with connect() as conn:
        if is_correct:
            conn.execute("UPDATE words SET correct = correct + 1 WHERE id = ?", (word_id,))
        else:
            conn.execute("UPDATE words SET wrong = wrong + 1 WHERE id = ?", (word_id,))
        conn.execute(
            "INSERT INTO quiz (word_id, correct, day, created_at) VALUES (?, ?, ?, ?)",
            (word_id, 1 if is_correct else 0, today, datetime.now().isoformat(timespec="seconds")),
        )
        conn.execute(
            "INSERT INTO streak (day, questions, right) VALUES (?, 1, ?) "
            "ON CONFLICT(day) DO UPDATE SET questions = questions + 1, right = right + ?",
            (today, 1 if is_correct else 0, 1 if is_correct else 0),
        )
        conn.commit()


def stats() -> dict:
    with connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM words").fetchone()[0]
        learned = conn.execute("SELECT COUNT(*) FROM words WHERE correct >= 2").fetchone()[0]
        weak = conn.execute("SELECT COUNT(*) FROM words WHERE wrong > correct").fetchone()[0]
        answered = conn.execute("SELECT COUNT(*) FROM quiz").fetchone()[0]
        right = conn.execute("SELECT COALESCE(SUM(correct), 0) FROM quiz").fetchone()[0]
        days = conn.execute("SELECT COUNT(*) FROM streak").fetchone()[0]
    return {
        "total": total,
        "learned": learned,
        "weak": weak,
        "answered": answered,
        "right": right,
        "days": days,
    }


def streak_days() -> int:
    """Сколько дней подряд занимался (по таблице streak)."""
    with connect() as conn:
        rows = conn.execute("SELECT day FROM streak ORDER BY day DESC").fetchall()
    if not rows:
        return 0
    from datetime import timedelta

    days = [date.fromisoformat(r["day"]) for r in rows]
    streak = 1
    cursor = days[0]
    for day in days[1:]:
        if cursor - day == timedelta(days=1):
            streak += 1
            cursor = day
        elif cursor - day == timedelta(days=0):
            continue
        else:
            break
    return streak
