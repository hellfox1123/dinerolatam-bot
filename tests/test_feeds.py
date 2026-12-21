import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from bot.feeds import build_candidates, normalize_url, title_key
from bot.storage import Source, Storage


def test_normalize_url_strips_tracking_and_fragment():
    a = normalize_url("https://www.Example.com/news/1/?utm_source=tg&id=5#top")
    b = normalize_url("http://example.com/news/1?id=5")
    assert a == b


def test_title_key_ignores_case_accents_and_punctuation():
    assert title_key("El dólar sube: récord histórico!") == title_key("el dolar sube record historico")
    assert title_key("Corto") == ""


def test_build_candidates_filters_old_published_and_non_financial():
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)

    def entry(n, title, hours_ago):
        ts = (now - timedelta(hours=hours_ago)).timetuple()
        return {"link": f"https://x/{n}", "title": title, "description": "",
                "published_parsed": time.struct_time(ts)}

    entries = [
        entry(1, "El dólar sube con fuerza hoy", 1),
        entry(2, "La inflación baja en México este mes", 48),     # занадто стара
        entry(3, "Gana el equipo local el partido", 1),           # не фінанси
        entry(4, "El banco central sube la tasa de interés", 2),  # вже опублікована
    ]
    published = {normalize_url("https://x/4")}
    result = build_candidates(Source(1, "u", "S", 0, False, "MX"), entries,
                              lambda u, t: u in published, max_age_hours=24, now=now)
    assert [(c.link, c.country) for c in result] == [("https://x/1", "MX")]


def test_storage_dedup_and_fail_alert(tmp_path):
    db = Storage(tmp_path / "t.db")
    db.add_source("https://a/rss", "A")
    src = db.list_sources()[0]
    alerts = [db.record_source_result(src.id, False) for _ in range(4)]
    assert alerts == [False, False, True, False]
    assert db.record_source_result(src.id, True) is False

    db.add_history("https://a/1", "k1", "Titulo", "t1", "A")
    assert db.is_published("k1", "zzz")
    assert db.is_published("other", "t1")
    assert not db.is_published("other", "")
    db.close()


def test_sources_are_migrated_once_in_an_old_database(tmp_path):
    # База до появи країн: без колонки country, зі старим набором джерел
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""CREATE TABLE sources (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL, fail_streak INTEGER NOT NULL DEFAULT 0, alerted INTEGER NOT NULL DEFAULT 0,
        added_at TEXT NOT NULL);
        INSERT INTO sources(url, name, added_at) VALUES ('https://keep', 'K', ''), ('https://drop', 'D', ''),
        ('https://admin', 'Mine', '');""")
    old.close()
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"version": 2, "retired": ["https://drop"], "sources": [
        {"url": "https://keep", "name": "K", "country": "AR"},
        {"url": "https://new", "name": "N", "country": "VE"}]}), encoding="utf-8")
    db = Storage(path)
    db.sync_sources(seed)
    assert {s.url: s.country for s in db.list_sources()} == {"https://keep": "AR", "https://admin": "",
                                                            "https://new": "VE"}
    db.remove_source(next(s.id for s in db.list_sources() if s.url == "https://new"))
    db.sync_sources(seed)      # видалене адміном не повертається
    assert len(db.list_sources()) == 2
    db.close()
