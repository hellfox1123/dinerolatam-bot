import pytest

from bot.formatting import clean_text, contains_any, detect_country, is_money_news, normalize_for_match


def test_keywords_match_whole_words_only():
    # Раніше "gas" спрацьовував на «Vargas», "euro" — на «neurología»
    assert not contains_any(normalize_for_match("Vargas visita neurología"), ("gas", "euro"))


@pytest.mark.parametrize("title,expected", [
    ("Suben las JUBILACIONES en enero", True),
    ("Los PRECIOS se disparan", True),
    ("Tacos al pastor con vino: 4 opciones para regalar", False),
    ("Tasa de Cambio BCV 22 de diciembre de 2026: 948,4638 Bs/USD", False),   # це вже є в картці
    ("Dólar blue hoy: a cuánto cotiza", False),
    ("Precio del dólar hoy 21 de diciembre", False),
])
def test_money_news(title, expected):
    assert is_money_news(title) is expected


@pytest.mark.parametrize("title,description,source,expected", [
    ("Sube el salario mínimo", "", "MX", "MX"),
    ("En Colombia aprueban reforma fiscal", "", "VE", "CO"),              # заголовок важливіший за видання
    ("El Banco Central Europeo aconseja guardar efectivo", "", "MX", None),
    ("Colombia propone zona franca con Venezuela", "", "VE", "VE"),
    ("Colombia propone zona franca con Venezuela", "", "MX", None),
    ("Dejarán de pagar el impuesto", "El Gobierno de Colombia informó", "", "CO"),
    ("Suben las tasas", "", "", None),
])
def test_detect_country(title, description, source, expected):
    assert detect_country(title, description, source) == expected


def test_clean_text_decodes_entities_once():
    assert clean_text("<p>Bonos &amp; acciones</p>") == "Bonos & acciones"
