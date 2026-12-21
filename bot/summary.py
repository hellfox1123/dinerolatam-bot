# 🌙 Вечірній підсумок: чотири курси, зміна за 24 години і посилання на новину дня

import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .core import notify_admin, publish_text, save_rate_base, schedule_daily, svc
from .formatting import escape_attr, escape_html
from .market import CARD_TZ, COUNTRIES, fetch_quotes, format_number, money, tracked_quote
from .news import news_today

_LABELS = {"AR": "Blue", "VE": "Paralelo", "MX": "Dólar", "CO": "TRM"}


def daily_change(db, country, quotes, now):
    """Зміна у відсотках або None, якщо чесно порівняти немає з чим."""
    quote = tracked_quote(country.code, quotes)
    today = now.astimezone(ZoneInfo(country.tz)).date()
    if country.code == "CO":
        # TRM діє цілий день: порівнюємо завтрашній із сьогоднішнім
        if "trm_next" not in quotes or "trm" not in quotes:
            return None
        before = quotes["trm"].value
    elif quote.day < today:
        return None
    else:
        before = db.rate_at(country.code, now - timedelta(hours=24))
    return (quote.value / before - 1) * 100 if before else None


def _line(db, country, quotes, now):
    quote = tracked_quote(country.code, quotes)
    today = now.astimezone(ZoneInfo(country.tz)).date()
    label = _LABELS[country.code] + (f" ({quote.day.strftime('%d/%m')})" if quote.day != today else "")
    line = f"{country.flag} {label}: <b>{money(country, quote.value)}</b>"
    change = daily_change(db, country, quotes, now)
    if change is None:
        return line, False
    if abs(change) < 0.05:
        return f"{line} · sin cambios", True
    return f"{line} · {'🔺' if change > 0 else '🔻'} {format_number(abs(change), 1)}%", True


def _news_link(s, now):
    last = news_today(s.db, now)
    # Посилання на пост можливе лише для публічного каналу
    if not last or not s.cfg.channel.startswith("@"):
        return None
    return f'📰 <a href="https://t.me/{s.cfg.channel[1:]}/{last["message_id"]}">Noticia del día</a>'


def format_summary(s, quotes, now):
    """HTML підсумку або None, якщо немає жодного курсу."""
    lines = [_line(s.db, c, quotes[c.code], now) for c in COUNTRIES if tracked_quote(c.code, quotes[c.code])]
    if not lines:
        return None
    blocks = [f"🌙 <b>Resumen del día · {now.astimezone(CARD_TZ).strftime('%d/%m')}</b>",
              "\n".join(line for line, _ in lines)]
    if any(has_change for _, has_change in lines):
        blocks.append("<i>Variación frente al día anterior</i>")
    blocks += [_news_link(s, now),
               f'📢 <a href="{escape_attr(s.cfg.channel_link)}">{escape_html(s.cfg.channel_name)}</a>',
               "#Dólar #ResumenDelDía"]
    return "\n\n".join(b for b in blocks if b)


async def build_summary(s, now=None):
    now = now or datetime.now(timezone.utc)
    quotes = await fetch_quotes(s.http, now)
    return format_summary(s, quotes, now), quotes


async def publish_summary(bot, s, now=None):
    text, quotes = await build_summary(s, now)
    if not text or not await publish_text(bot, s, text):
        return False
    # Підсумок теж показує курс, тому алерти далі рахують рух від нього
    for country in COUNTRIES:
        quote = tracked_quote(country.code, quotes[country.code])
        if quote:
            save_rate_base(s.db, country.code, quote)
    return True


async def summary_job(context):
    s = svc(context)
    if s.paused:
        logging.info("⏸ Бот на паузі, підсумок дня пропущено")
        return
    if not await publish_summary(context.bot, s):
        await notify_admin(context.bot, s, "⚠️ Не вдалося опублікувати підсумок дня.")


def schedule_summary(app):
    s = svc(app)
    schedule_daily(app, "summary", summary_job, s.summary_enabled, s.summary_time)
