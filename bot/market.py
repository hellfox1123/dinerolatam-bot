# 💵 Долар і USDT в Аргентині, Венесуелі, Мексиці та Колумбії + інфляція — живі дані з відкритих API

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

import httpx

from .formatting import channel_line, escape_attr, escape_html

# ============================================================
# 🌐 ДЖЕРЕЛА (усі без ключа)
#     Колумбія: беремо офіційний TRM з datos.gov.co, бо co.dolarapi.com
#     віддавав дані десятиденної давності.
# ============================================================

AR_URL = "https://dolarapi.com/v1/dolares"
VE_URL = "https://ve.dolarapi.com/v1/dolares"
MX_URL = "https://mx.dolarapi.com/v1/cotizaciones/usd"
MX_LIVE_URL = "https://api.bitso.com/v3/ticker"   # біржовий USD/MXN у реальному часі
CO_URL = "https://www.datos.gov.co/resource/32sa-8pi3.json"
USDT_URL = "https://criptoya.com/api/usdt/{fiat}/1"

FETCH_ATTEMPTS = 2
MAX_QUOTE_AGE_DAYS = 5          # старіший курс не показуємо зовсім (вихідні + свята ще проходять)
USDT_MAX_AGE = timedelta(hours=1)
USDT_MAX_DEVIATION = 0.10       # біржі, що відхиляються від медіани більше ніж на 10%, відкидаємо
USDT_MIN_EXCHANGES = 3

CARD_TZ = ZoneInfo("America/Bogota")


@dataclass(frozen=True)
class Country:
    code: str
    flag: str
    name: str
    fiat: str
    tz: str
    decimals: int
    symbol: str = "$"


COUNTRIES = (
    Country("AR", "🇦🇷", "Argentina", "ars", "America/Argentina/Buenos_Aires", 0),
    Country("VE", "🇻🇪", "Venezuela", "ves", "America/Caracas", 2, "Bs "),
    Country("MX", "🇲🇽", "México", "mxn", "America/Mexico_City", 2),
    Country("CO", "🇨🇴", "Colombia", "cop", "America/Bogota", 2),
)


@dataclass(frozen=True)
class Quote:
    label: str
    value: float
    day: date      # дата, на яку діє курс, у часовому поясі країни


@dataclass
class Snapshot:
    now: datetime
    quotes: dict = field(default_factory=dict)   # код країни → {ключ: Quote}
    usdt: dict = field(default_factory=dict)     # код країни → ціна купівлі USDT

    @property
    def missing(self):
        """Чого не вдалося отримати — для сповіщення адміна."""
        result = [f"{c.flag} {c.name}: курс" for c in COUNTRIES if not visible_quotes(self.quotes.get(c.code, {}))]
        result += [f"{c.flag} {c.name}: USDT" for c in COUNTRIES if self.usdt.get(c.code) is None]
        return result


# ============================================================
# 📥 ОТРИМАННЯ
# ============================================================

async def _get_json(client, url, params=None):
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            response = await client.get(url, params=params, timeout=10)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as e:
            logging.warning(f"⚠️ {url}: спроба {attempt}/{FETCH_ATTEMPTS} невдала ({type(e).__name__}: {e})")
    logging.error(f"❌ Джерело курсів не відповіло: {url}")
    return None


def _positive(value):
    """Число > 0 або None (API іноді віддають null, 0 чи рядок)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number < float("inf") else None


def _local_day(raw, tz):
    moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    # Опівніч UTC — це дата без часу (так робить mx.dolarapi.com): переведення
    # в місцевий пояс зсунуло б її на день назад.
    if moment.utcoffset() in (None, timedelta(0)) and (moment.hour, moment.minute, moment.second) == (0, 0, 0):
        return moment.date()
    return moment.astimezone(ZoneInfo(tz)).date()


def _quote(label, value, raw_date, tz):
    number = _positive(value)
    if number is None or not raw_date:
        return None
    return Quote(label, number, _local_day(raw_date, tz))


def _pick(items, id_field, value_field, wanted, tz):
    """З відповіді dolarapi вибирає потрібні курси: wanted = {ключ: підпис}."""
    by_id = {item.get(id_field): item for item in items}
    result = {}
    for key, label in wanted.items():
        item = by_id.get(key) or {}
        quote = _quote(label, item.get(value_field), item.get("fechaActualizacion"), tz)
        if quote:
            result[key] = quote
    return result


async def _fetch_ar(client, country, now):
    data = await _get_json(client, AR_URL)
    return _pick(data or [], "casa", "venta",
                 {"blue": "Blue", "bolsa": "MEP", "oficial": "Oficial"}, country.tz)


async def _fetch_ve(client, country, now):
    data = await _get_json(client, VE_URL)
    return _pick(data or [], "fuente", "promedio",
                 {"oficial": "BCV", "paralelo": "Paralelo"}, country.tz)


async def _fetch_mx(client, country, now):
    data = await _get_json(client, MX_URL) or {}
    live = (await _get_json(client, MX_LIVE_URL, {"book": "usd_mxn"}) or {}).get("payload") or {}
    result = {}
    fix = _quote("FIX", data.get("fix"), data.get("fechaActualizacion"), country.tz)
    if fix:
        result["fix"] = fix
    bid, ask = _positive(live.get("bid")), _positive(live.get("ask"))
    market = _quote("Mercado", (bid + ask) / 2, live.get("created_at"), country.tz) if bid and ask else None
    if market:
        result["mercado"] = market
    return result


async def _fetch_co(client, country, now):
    rows = await _get_json(client, CO_URL, {"$limit": 5, "$order": "vigenciadesde DESC"})
    today = now.astimezone(ZoneInfo(country.tz)).date()
    result = {}
    # Рядки від найновішого. Ввечері вже публікують TRM на завтра: для картки беремо
    # той, що діє сьогодні, а завтрашній (trm_next) потрібен лише алертам
    for row in rows or []:
        start = date.fromisoformat(row["vigenciadesde"][:10])
        end = date.fromisoformat(row["vigenciahasta"][:10])
        value = _positive(row.get("valor"))
        if not value:
            continue
        if start > today:
            result["trm_next"] = Quote("TRM", value, start)
        else:
            result["trm"] = Quote("TRM", value, min(end, today))
            break
    return result


_FETCHERS = {"AR": _fetch_ar, "VE": _fetch_ve, "MX": _fetch_mx, "CO": _fetch_co}


def usdt_price(exchanges, now):
    """Медіанна ціна купівлі USDT з комісією. Нулі, застарілі ціни й викиди
    окремих бірж відкидаються; якщо надійних бірж замало — None."""
    prices = []
    for item in exchanges.values():
        if not isinstance(item, dict):
            continue
        price, stamp = _positive(item.get("totalAsk")), _positive(item.get("time"))
        if price and stamp and now.timestamp() - stamp <= USDT_MAX_AGE.total_seconds():
            prices.append(price)
    if not prices:
        return None
    middle = median(prices)
    prices = [p for p in prices if abs(p / middle - 1) <= USDT_MAX_DEVIATION]
    return median(prices) if len(prices) >= USDT_MIN_EXCHANGES else None


async def _fetch_country(client, country, now):
    # Зміна формату в одному API не повинна зривати всю картку
    try:
        quotes = await _FETCHERS[country.code](client, country, now)
        today = now.astimezone(ZoneInfo(country.tz)).date()
        return {k: q for k, q in quotes.items() if (today - q.day).days <= MAX_QUOTE_AGE_DAYS}
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        logging.error(f"❌ Несподіваний формат курсів ({country.name}): {type(e).__name__}: {e}")
        return {}


async def _fetch_usdt(client, country, now):
    data = await _get_json(client, USDT_URL.format(fiat=country.fiat))
    return usdt_price(data, now) if isinstance(data, dict) else None


async def fetch_quotes(client, now):
    results = await asyncio.gather(*(_fetch_country(client, c, now) for c in COUNTRIES))
    return {c.code: quotes for c, quotes in zip(COUNTRIES, results)}


async def fetch_snapshot(client, now=None):
    now = now or datetime.now(timezone.utc)
    quotes, usdt = await asyncio.gather(
        fetch_quotes(client, now),
        asyncio.gather(*(_fetch_usdt(client, c, now) for c in COUNTRIES)),
    )
    return Snapshot(now, quotes, {c.code: price for c, price in zip(COUNTRIES, usdt)})


# Курс, за рухом якого стежать алерти
_TRACKED = {"AR": ("blue",), "VE": ("paralelo",), "MX": ("mercado",), "CO": ("trm_next", "trm")}


def tracked_quote(code, quotes):
    return next((quotes[key] for key in _TRACKED[code] if key in quotes), None)


def visible_quotes(quotes):
    """Курси, які показує картка."""
    return {key: q for key, q in quotes.items() if key != "trm_next"}


# ============================================================
# 🗞 РАНКОВА КАРТКА
# ============================================================

def format_number(value, decimals=2):
    # 1565.5 → 1.565,50
    return f"{value:,.{decimals}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def money(country, value):
    return f"{country.symbol}{format_number(value, country.decimals)}"


def _country_line(country, quotes, now):
    quotes = visible_quotes(quotes)
    today = now.astimezone(ZoneInfo(country.tz)).date()
    days = {q.day for q in quotes.values()}
    shared_day = days.pop() if len(days) == 1 else None

    def mark(day):
        return f" ({day.strftime('%d/%m')})" if day and day != today else ""

    # Якщо курс не сьогоднішній, чесно показуємо його дату
    parts = [f"{q.label} {money(country, q.value)}" + ("" if shared_day else mark(q.day))
             for q in quotes.values()]
    line = f"{country.flag} " + " · ".join(parts) + mark(shared_day)
    if country.code == "VE" and {"oficial", "paralelo"} <= quotes.keys():
        gap = (quotes["paralelo"].value / quotes["oficial"].value - 1) * 100
        line += f" (brecha {format_number(gap, 0)}%)"
    return line


def format_rates_card(snapshot, channel_link, channel_name):
    """HTML картки або None, якщо немає жодного курсу: вигаданих чи
    застарілих цифр бот не публікує."""
    lines = [_country_line(c, snapshot.quotes[c.code], snapshot.now)
             for c in COUNTRIES if visible_quotes(snapshot.quotes.get(c.code, {}))]
    if not lines:
        return None

    today = snapshot.now.astimezone(CARD_TZ)
    blocks = [f"💵 <b>Dólar hoy · {today.strftime('%d/%m')}</b>", "\n".join(lines)]

    usdt = [f"{c.flag} {money(c, snapshot.usdt[c.code])}"
            for c in COUNTRIES if snapshot.usdt.get(c.code) is not None]
    if usdt:
        blocks.append("🪙 <b>Comprar 1 USDT</b>\n" + " · ".join(usdt))

    blocks.append("<i>Fuentes: DolarApi, CriptoYa, Bitso, datos.gov.co</i>\n"
                  f'📢 <a href="{escape_attr(channel_link)}">{escape_html(channel_name)}</a>')
    blocks.append("#Dólar #USDT #DólarBlue #BCV #TRM")
    return "\n\n".join(blocks)


async def build_rates_post(client, channel_link, channel_name):
    return format_rates_card(await fetch_snapshot(client), channel_link, channel_name)


# ============================================================
# 📈 ІНФЛЯЦІЯ — World Bank Open Data API (без ключа)
#     Індикатор FP.CPI.TOTL.ZG, mrnev=1 = остання наявна річна цифра по країні.
#     Це офіційна річна статистика, тому пост завжди чесно вказує рік даних.
# ============================================================

WB_COUNTRIES = {
    "ARG": ("🇦🇷", "Argentina"),
    "MEX": ("🇲🇽", "México"),
    "COL": ("🇨🇴", "Colombia"),
    "CHL": ("🇨🇱", "Chile"),
    "PER": ("🇵🇪", "Perú"),
    "BRA": ("🇧🇷", "Brasil"),
    "URY": ("🇺🇾", "Uruguay"),
    "VEN": ("🇻🇪", "Venezuela"),
}


async def fetch_inflation_data(client):
    codes = ";".join(WB_COUNTRIES.keys())
    url = f"https://api.worldbank.org/v2/country/{codes}/indicator/FP.CPI.TOTL.ZG"
    params = {"format": "json", "mrnev": 1, "per_page": 100}
    try:
        response = await client.get(url, params=params, timeout=20)
        data = response.json()
        if not isinstance(data, list) or len(data) < 2 or not data[1]:
            return None
        results = {}
        for item in data[1]:
            iso3 = item.get("countryiso3code")
            val = item.get("value")
            if iso3 and val is not None:
                results[iso3] = (val, item.get("date"))
        return results or None
    except (httpx.HTTPError, ValueError) as e:
        logging.error(f"❌ Помилка отримання даних інфляції: {e}")
        return None


async def build_inflation_post(client, channel_link, channel_name):
    """Готовий пост з інфляцією. Повертає None, якщо World Bank API не відповіло."""
    data = await fetch_inflation_data(client)
    if not data:
        return None

    rows = []
    for iso3, (flag, name) in WB_COUNTRIES.items():
        if iso3 in data:
            val, year = data[iso3]
            rows.append((val, flag, name, year))
    rows.sort(reverse=True)

    lines = ["📈 <b>Inflación en Latinoamérica</b>", ""]
    lines.append("Última cifra anual oficial disponible por país (Banco Mundial):")
    lines.append("")
    for val, flag, name, year in rows:
        lines.append(f"{flag} {escape_html(name)}: {val:.1f}% ({year})")
    lines.append("")
    lines.append("ℹ️ Cada país reporta su año más reciente disponible; los organismos "
                 "internacionales publican estas cifras con cierto rezago respecto a "
                 "los datos mensuales de cada banco central.")
    lines.append("")
    lines.append(channel_line(channel_link, channel_name))
    lines.append("")
    lines.append("#Inflación #Economía #LatAm")
    return "\n".join(lines)
