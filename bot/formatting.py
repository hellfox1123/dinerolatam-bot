# 🎯 Відбір новин про гроші, визначення країни та очищення тексту

import html
import re
import unicodedata
from functools import lru_cache


# ============================================================
# 🔤 ПОШУК КЛЮЧОВИХ СЛІВ
#     Шукаємо цілі слова (з можливим закінченням множини -s/-es), а не підрядки:
#     раніше "gas" спрацьовував на «Vargas», "euro" — на «neurología».
#     Наголоси прибираємо з обох боків, щоб «inversión» знаходило «inversiones».
# ============================================================

def strip_accents(text):
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_for_match(text):
    return strip_accents(text).lower()


@lru_cache(maxsize=None)
def _words_pattern(words):
    alternatives = "|".join(re.escape(normalize_for_match(w)) for w in words)
    return re.compile(rf"\b(?:{alternatives})(?:s|es)?\b")


def contains_any(normalized_text, words):
    return bool(_words_pattern(tuple(words)).search(normalized_text))


# ============================================================
# 💼 НОВИНИ ПРО ГРОШІ
#     Дивимось лише на заголовок: в описі слово "precio" трапляється майже всюди.
# ============================================================

_MONEY_WORDS = (
    "dólar", "tipo de cambio", "tasa de cambio", "peso", "bolívar", "divisa", "remesa", "cepo",
    "inflación", "precio", "tarifa", "canasta básica", "costo de vida",
    "salario", "sueldo", "aguinaldo", "bono", "pensión", "pensionado", "jubilación", "jubilado", "subsidio",
    "impuesto", "iva", "arancel", "reforma tributaria", "reforma fiscal",
    "tasa", "crédito", "préstamo", "hipoteca", "alquiler", "ahorro", "ahorrar", "deuda", "efectivo",
    "banco central", "bcv", "bcra", "banxico", "banrep", "banco de la república", "reservas",
    "usdt", "criptomoneda", "cripto", "bitcoin", "billetera", "transferencia", "gasolina", "combustible",
)

# Щоденні котирування вже є в картці, решта — клікбейт про гроші
_UNWANTED = re.compile(
    r"\bdolar(?: \w+)? hoy\b|\bprecio (?:de el |del )(?:dolar|euro)\b|\btasa de cambio bcv\b|\ba cuanto\b"
    r"|\bhoroscopo|\bloteria|\bquiniela|\bmelate\b|\bbaloto\b|\breceta")


def is_money_news(title):
    text = normalize_for_match(title)
    return contains_any(text, _MONEY_WORDS) and not _UNWANTED.search(text)


# ============================================================
# 🌎 КРАЇНА НОВИНИ
# ============================================================

_COUNTRY_WORDS = {
    "AR": ("argentina", "argentino", "bcra", "indec", "anses", "milei", "caputo"),
    "VE": ("venezuela", "venezolano", "venezolana", "bcv", "bolívar", "caracas"),
    "MX": ("méxico", "mexicano", "mexicana", "banxico", "infonavit", "sheinbaum"),
    "CO": ("colombia", "colombiano", "colombiana", "banrep", "banco de la república", "minhacienda", "dian"),
}
_FOREIGN_WORDS = (
    "banco central europeo", "bce", "europa", "españa", "francia", "alemania", "reino unido", "japón", "china",
    "rusia", "ucrania", "chile", "perú", "brasil", "ecuador", "bolivia", "uruguay", "paraguay", "panamá", "cuba",
)


def detect_country(title, description, source_country=""):
    """Код країни або None. Одна країна в заголовку важливіша за країну видання;
    новини про інші країни та про кілька відразу пропускаємо."""
    text = normalize_for_match(title)
    named = [code for code, words in _COUNTRY_WORDS.items() if contains_any(text, words)]
    if len(named) == 1:
        return named[0]
    if named:
        return source_country if source_country in named else None
    if contains_any(text, _FOREIGN_WORDS):
        return None
    if source_country:
        return source_country
    text = normalize_for_match(description)
    named = [code for code, words in _COUNTRY_WORDS.items() if contains_any(text, words)]
    return named[0] if len(named) == 1 else None


# ============================================================
# ✂️ ОЧИЩЕННЯ ТА ЕКРАНУВАННЯ
# ============================================================

def escape_html(text):
    """Екранування тексту для HTML parse_mode Telegram."""
    return html.escape(text or "", quote=False)


def escape_attr(text):
    """Екранування для значення атрибута (href): лапки теж треба екранувати,
    інакше `"` в URL ламає розмітку."""
    return html.escape(text or "", quote=True)


def clean_text(raw):
    """Прибирає HTML-теги й декодує сутності (&amp; → &). Без html.unescape
    сутності з RSS екранувались повторно і в пості з'являлось «&amp;»."""
    no_tags = re.sub(r'<[^>]+>', ' ', raw or '')
    return re.sub(r'\s+', ' ', html.unescape(no_tags)).strip()


def channel_line(channel_link, channel_name):
    return f'📢 Fuente: <a href="{escape_attr(channel_link)}">{escape_html(channel_name)}</a>'
