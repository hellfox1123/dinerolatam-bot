# 🔄 Спільні сервіси, публікація в канал, ранкова картка, планувальник задач

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from telegram import LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import TelegramError

from .config import Config
from .feeds import fetch_many
from .formatting import escape_html
from .market import COUNTRIES, fetch_snapshot, format_rates_card, tracked_quote, visible_quotes
from .storage import Storage

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


@dataclass
class Services:
    cfg: Config
    db: Storage
    http: httpx.AsyncClient
    llm: object = None            # клієнт Claude або None, якщо ключа немає
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    news_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    news_draft: object = None     # новина з попереднього перегляду, ще не опублікована

    # ---------- налаштування з бази ----------

    @property
    def paused(self):
        return self.db.get("paused", False)

    @property
    def daily_rates_enabled(self):
        return self.db.get("daily_rates_enabled", self.cfg.daily_rates_enabled)

    @property
    def daily_rates_time(self):
        return self.db.get("daily_rates_time", self.cfg.daily_rates_time)

    @property
    def news_enabled(self):
        return self.db.get("news_enabled", True)

    @property
    def news_time(self):
        return self.db.get("news_time", self.cfg.news_time)

    @property
    def summary_enabled(self):
        return self.db.get("summary_enabled", True)

    @property
    def summary_time(self):
        return self.db.get("summary_time", self.cfg.summary_time)


def svc(context_or_app):
    app = getattr(context_or_app, "application", context_or_app)
    return app.bot_data["svc"]


def parse_hhmm(value):
    """'09:30' → (9, 30) або None."""
    try:
        hours, minutes = (int(p) for p in value.strip().split(":"))
    except (ValueError, AttributeError):
        return None
    if 0 <= hours < 24 and 0 <= minutes < 60:
        return hours, minutes
    return None


# ============================================================
# 📤 НАДСИЛАННЯ
# ============================================================

async def notify_admin(bot, s, text):
    try:
        await bot.send_message(s.cfg.admin_id, text, parse_mode=ParseMode.HTML,
                               link_preview_options=NO_PREVIEW)
    except TelegramError as e:
        logging.error(f"❌ Не вдалося написати адміну: {e}")


async def send_to_channel(bot, s, text):
    """Повертає надіслане повідомлення або None."""
    try:
        return await bot.send_message(s.cfg.channel, text, parse_mode=ParseMode.HTML,
                                      link_preview_options=NO_PREVIEW)
    except TelegramError as e:
        logging.error(f"❌ Не вдалося опублікувати в канал: {e}")
        return None


async def publish_text(bot, s, text):
    return await send_to_channel(bot, s, text) is not None


async def verify_sources_report(s):
    """Діагностика: перевіряє кожне джерело наживо."""
    sources = s.db.list_sources()
    if not sources:
        return "❌ Немає налаштованих джерел."
    results = await fetch_many(s.http, [src.url for src in sources])
    lines = ["🕵️ <b>Перевірка RSS-джерел</b>", ""]
    for i, (source, result) in enumerate(zip(sources, results), 1):
        if result.ok:
            lines.append(f"{i}. ✅ {escape_html(source.name)} — {len(result.entries)} новин")
        else:
            lines.append(f"{i}. ❌ {escape_html(source.name)} — {escape_html(result.error or 'немає відповіді')}")
        lines.append(f"    <code>{escape_html(source.url)}</code>")
    return "\n".join(lines)


# ============================================================
# 💵 КАРТКА З КУРСАМИ
# ============================================================

def rate_base(db, code):
    """Останній опублікований курс країни {"value", "day"} — від нього рахуються алерти."""
    return db.get(f"rate_base:{code}")


def save_rate_base(db, code, quote):
    db.set(f"rate_base:{code}", {"value": quote.value, "day": quote.day.isoformat()})


async def publish_rates_card(bot, s):
    """Повертає (чи опубліковано, знімок курсів)."""
    snapshot = await fetch_snapshot(s.http)
    post = format_rates_card(snapshot, s.cfg.channel_link, s.cfg.channel_name)
    if not post or not await publish_text(bot, s, post):
        return False, snapshot
    for country in COUNTRIES:
        quote = tracked_quote(country.code, visible_quotes(snapshot.quotes[country.code]))
        if quote:
            save_rate_base(s.db, country.code, quote)
    return True, snapshot


def time_to_next_card(s, now):
    """Скільки лишилося до щоденної картки, або None, якщо вона вимкнена."""
    hhmm = parse_hhmm(s.daily_rates_time)
    if not s.daily_rates_enabled or not hhmm:
        return None
    local = now.astimezone(ZoneInfo(s.cfg.timezone))
    card = local.replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
    return card - local if card > local else card + timedelta(days=1) - local


# ============================================================
# ⏰ ПЛАНУВАЛЬНИК
# ============================================================

async def daily_rates_job(context):
    s = svc(context)
    if s.paused:
        logging.info("⏸ Бот на паузі, щоденний пост з курсами пропущено")
        return
    ok, snapshot = await publish_rates_card(context.bot, s)
    if not ok:
        await notify_admin(context.bot, s, "⚠️ Не вдалося опублікувати ранкову картку з курсами.")
    elif snapshot.missing:
        await notify_admin(context.bot, s, "⚠️ Ранкова картка вийшла без частини даних:\n• "
                           + "\n• ".join(snapshot.missing))


def schedule_daily(app, name, job, enabled, hhmm):
    """Ставить щоденну задачу на час «ГГ:ХХ», замінюючи попередню з тією самою назвою."""
    for old in app.job_queue.get_jobs_by_name(name):
        old.schedule_removal()
    at = parse_hhmm(hhmm)
    if enabled and at:
        tz = ZoneInfo(svc(app).cfg.timezone)
        app.job_queue.run_daily(job, time=dtime(*at, tzinfo=tz), name=name)


def schedule_daily_rates(app):
    s = svc(app)
    schedule_daily(app, "daily_rates", daily_rates_job, s.daily_rates_enabled, s.daily_rates_time)
