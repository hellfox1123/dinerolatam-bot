# 📰 Одна новина на день: збір з RSS, вибір країни по черзі, переказ і публікація

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from .core import notify_admin, schedule_daily, send_to_channel, svc
from .feeds import build_candidates, fetch_many
from .formatting import escape_attr, escape_html
from .market import COUNTRIES
from .storage import FAIL_ALERT_THRESHOLD
from .writer import WriterError, write_news

MAX_CANDIDATES = 12    # скільки найсвіжіших новин країни показуємо моделі


@dataclass
class NewsPost:
    country: object
    candidate: object
    text: str
    problem: str = ""     # чому вийшов лише заголовок із посиланням


def format_news(country, candidate, draft=None):
    source = f'Fuente: <a href="{escape_attr(candidate.link)}">{escape_html(candidate.source_name)}</a>'
    if draft is None:
        return f"{country.flag} <b>{escape_html(candidate.title)}</b>\n\n{source}"
    return "\n\n".join([
        f"{country.flag} <b>{escape_html(draft.headline.strip())}</b>",
        escape_html(draft.summary.strip()),
        f"💡 <b>Para tu bolsillo:</b> {escape_html(draft.impact.strip())}",
        source,
    ])


async def collect_candidates(bot, s):
    """Код країни → свіжі неопубліковані новини про гроші, від найновішої."""
    sources = s.db.list_sources()
    results = await fetch_many(s.http, [src.url for src in sources])
    by_country = {c.code: [] for c in COUNTRIES}
    for source, result in zip(sources, results):
        # 🩺 Сповіщаємо адміна, якщо джерело кілька перевірок поспіль не дає новин
        if s.db.record_source_result(source.id, result.ok):
            await notify_admin(
                bot, s,
                f"⚠️ Джерело <b>{escape_html(source.name)}</b> не віддає новин уже "
                f"{FAIL_ALERT_THRESHOLD} перевірки поспіль ({escape_html(result.error)}).\n"
                f"URL: <code>{escape_html(source.url)}</code>\n\n"
                f"Можливо, посилання застаріло і його треба замінити: /menu → 📰 Джерела.")
        for candidate in build_candidates(source, result.entries, s.db.is_published, s.cfg.max_news_age_hours):
            by_country[candidate.country].append(candidate)
    return {code: _freshest(items) for code, items in by_country.items()}


def _freshest(items):
    far_past = datetime.min.replace(tzinfo=timezone.utc)
    unique, seen = [], set()
    for item in sorted(items, key=lambda c: c.published or far_past, reverse=True):
        if item.title_key and item.title_key in seen:
            continue
        seen.add(item.title_key)
        unique.append(item)
    return unique[:MAX_CANDIDATES]


def countries_in_turn(db):
    """Країни, починаючи з наступної після останньої опублікованої."""
    codes = [c.code for c in COUNTRIES]
    last = (db.get("news_last") or {}).get("country")
    start = codes.index(last) + 1 if last in codes else 0
    return COUNTRIES[start:] + COUNTRIES[:start]


async def prepare_news(bot, s):
    """Готовий пост або None, якщо сьогодні немає вартої новини."""
    by_country = await collect_candidates(bot, s)
    logging.info("🔍 Новини про гроші: " + ", ".join(f"{k} {len(v)}" for k, v in by_country.items()))
    for country in countries_in_turn(s.db):
        candidates = by_country[country.code]
        if not candidates:
            continue
        if s.llm is None:
            return NewsPost(country, candidates[0], format_news(country, candidates[0]),
                            "не задано ANTHROPIC_API_KEY")
        try:
            written = await write_news(s.llm, s.cfg.news_model, country.name, candidates)
        except WriterError as e:
            logging.error(f"❌ Переказ не вдався: {e}")
            candidate = e.candidate or candidates[0]
            return NewsPost(country, candidate, format_news(country, candidate), str(e))
        if written:
            candidate, draft = written
            return NewsPost(country, candidate, format_news(country, candidate, draft))
    return None


async def publish_news(bot, s, post, now=None):
    message = await send_to_channel(bot, s, post.text)
    if message is None:
        s.db.incr("errors")
        return False
    c = post.candidate
    s.db.add_history(c.link, c.url_key, c.title, c.title_key, c.source_name)
    s.db.incr("posts_published")
    now = now or datetime.now(timezone.utc)
    s.db.set("news_last", {"country": post.country.code, "at": now.isoformat(timespec="seconds"),
                           "message_id": message.message_id})
    s.news_draft = None
    return True


def news_today(db, now):
    """Запис про новину, якщо вона вже виходила цього дня (UTC)."""
    last = db.get("news_last")
    if last and datetime.fromisoformat(last["at"]).date() == now.astimezone(timezone.utc).date():
        return last
    return None


async def run_daily_news(bot, s, now=None):
    now = now or datetime.now(timezone.utc)
    async with s.news_lock:
        if news_today(s.db, now):
            logging.info("📰 Новина сьогодні вже була, пропускаємо")
            return False
        post = await prepare_news(bot, s)
        if post is None:
            logging.info("📭 Вартої новини сьогодні немає, пост не виходить")
            return False
        if not await publish_news(bot, s, post, now):
            await notify_admin(bot, s, "⚠️ Не вдалося опублікувати новину дня.")
            return False
        if post.problem:
            await notify_admin(bot, s, "⚠️ Новина дня вийшла без переказу, лише заголовок і посилання: "
                                       f"{escape_html(post.problem)}.")
        return True


async def news_job(context):
    s = svc(context)
    if s.paused:
        logging.info("⏸ Бот на паузі, новину дня пропущено")
        return
    await run_daily_news(context.bot, s)


def schedule_news(app):
    s = svc(app)
    schedule_daily(app, "news", news_job, s.news_enabled, s.news_time)
