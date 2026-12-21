# 🔔 Алерти: перевірка курсів кожні 10 хвилин і пост у канал при помітному русі.
# Рух рахується від останнього опублікованого в каналі курсу (картка або попередній алерт).

import logging
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from .core import notify_admin, publish_text, rate_base, save_rate_base, svc, time_to_next_card
from .formatting import escape_attr, escape_html
from .market import COUNTRIES, fetch_quotes, format_number, money, tracked_quote

CHECK_INTERVAL = 600
COOLDOWN = timedelta(hours=3)
QUIET_FROM, QUIET_TO = dtime(4, 0), dtime(12, 0)   # UTC
CARD_SOON = timedelta(hours=1)                     # перед карткою мовчимо: вона й покаже новий курс
SUSPICIOUS_PERCENT = 20                            # такий стрибок схожий на збій API — вирішує адмін
FAIL_ALERT_CHECKS = 18                             # 3 години без даних

DEFAULT_THRESHOLDS = {"AR": 2.0, "VE": 2.0, "MX": 1.0, "CO": 1.0}
THRESHOLD_MIN, THRESHOLD_MAX = 0.3, 15.0

# Назва курсу в заголовку і хештеги
_TITLES = {"AR": "Dólar blue", "VE": "Dólar paralelo", "MX": "Dólar", "CO": "TRM"}
_TAGS = {"AR": "#DólarBlue #Argentina", "VE": "#DólarParalelo #Venezuela",
         "MX": "#PesoMexicano #México", "CO": "#TRM #Colombia"}


# ---------- налаштування ----------

def alerts_enabled(db):
    return db.get("alerts_enabled", True)


def threshold(db, code):
    return db.get(f"alert_threshold:{code}", DEFAULT_THRESHOLDS[code])


def set_threshold(db, code, percent):
    db.set(f"alert_threshold:{code}", percent)


# ---------- рішення ----------

def is_quiet(s, now):
    if QUIET_FROM <= now.astimezone(timezone.utc).time() < QUIET_TO:
        return True
    left = time_to_next_card(s, now)
    return left is not None and left <= CARD_SOON


def format_alert(country, quotes, quote, base, change, now, channel_link, channel_name):
    verb = "sube" if change > 0 else "baja"
    icon = "📈" if change > 0 else "📉"
    today = now.astimezone(ZoneInfo(country.tz)).date()
    since = datetime.fromisoformat(base["day"]).strftime("%d/%m")
    # TRM публікують увечері на наступний день — пишемо, з якої дати він діє
    current = "Ahora" if quote.day <= today else f"Desde el {quote.day.strftime('%d/%m')}"
    lines = [f"{current}: <b>{money(country, quote.value)}</b>",
             f"Antes: {money(country, base['value'])} ({since})"]
    if country.code == "VE" and quotes.get("oficial"):
        gap = (quote.value / quotes["oficial"].value - 1) * 100
        lines.append(f"Brecha con el BCV: {format_number(gap, 0)}%")
    return "\n\n".join([
        f"{icon} {country.flag} <b>{_TITLES[country.code]} {verb} {format_number(abs(change), 1)}%</b>",
        "\n".join(lines),
        f'📢 <a href="{escape_attr(channel_link)}">{escape_html(channel_name)}</a>',
        f"#Dólar {_TAGS[country.code]}",
    ])


async def _track_failures(bot, s, country, ok):
    key = f"rate_fails:{country.code}"
    fails = 0 if ok else s.db.get(key, 0) + 1
    if fails != s.db.get(key, 0):
        s.db.set(key, fails)
    if fails == FAIL_ALERT_CHECKS:
        await notify_admin(bot, s, f"⚠️ {country.flag} {country.name}: курсу для алертів немає вже 3 години. "
                                   "Алерти по цій країні не виходять, поки джерело не відновиться.")


async def _check_country(bot, s, country, quotes, now):
    db, code = s.db, country.code
    quote = tracked_quote(code, quotes)
    await _track_failures(bot, s, country, quote is not None)
    if quote is None:
        return False
    db.add_rate(code, quote.value, now)
    if s.paused or not alerts_enabled(db):
        return False

    base = rate_base(db, code)
    if not base:
        save_rate_base(db, code, quote)      # перший запуск: лише запам'ятовуємо
        return False

    pending_key = f"alert_pending:{code}"
    change = (quote.value / base["value"] - 1) * 100
    if abs(change) < threshold(db, code) or is_quiet(s, now):
        if db.get(pending_key):
            db.set(pending_key, None)
        return False
    last = db.get(f"alert_last:{code}")
    if last and now - datetime.fromisoformat(last) < COOLDOWN:
        return False

    # Рух має підтвердитися наступною перевіркою: разовий збій API не стане алертом
    direction = "up" if change > 0 else "down"
    if db.get(pending_key) != direction:
        db.set(pending_key, direction)
        return False

    if abs(change) >= SUSPICIOUS_PERCENT:
        held_key = f"alert_held:{code}"
        if db.get(held_key) != base:
            db.set(held_key, base)
            await notify_admin(bot, s, f"🛑 {country.flag} {country.name}: курс змінився на {change:+.1f}% "
                                       f"({money(country, base['value'])} → {money(country, quote.value)}). "
                                       "Схоже на збій джерела, тому алерт не опубліковано. Якщо курс справжній, "
                                       "опублікуй картку: /menu → 💵 Курси. Далі відлік піде від неї.")
        return False

    text = format_alert(country, quotes, quote, base, change, now, s.cfg.channel_link, s.cfg.channel_name)
    if not await publish_text(bot, s, text):
        return False
    save_rate_base(db, code, quote)
    db.set(f"alert_last:{code}", now.isoformat())
    db.set(pending_key, None)
    logging.info(f"🔔 Алерт {code}: {change:+.2f}%")
    return True


async def check_alerts(bot, s, now=None):
    """Повертає кількість опублікованих алертів."""
    now = now or datetime.now(timezone.utc)
    quotes = await fetch_quotes(s.http, now)
    sent = 0
    for country in COUNTRIES:
        sent += await _check_country(bot, s, country, quotes[country.code], now)
    return sent


async def alerts_job(context):
    await check_alerts(context.bot, svc(context))


def schedule_alerts(app):
    app.job_queue.run_repeating(alerts_job, interval=CHECK_INTERVAL, first=30, name="alerts")
