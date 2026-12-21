import asyncio
from datetime import datetime, timezone

import httpx

from bot.market import fetch_snapshot, format_number, format_rates_card, usdt_price

NOW = datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc)


def _ar(casa, venta, day="2026-12-21T12:30:00.000Z"):
    return {"casa": casa, "venta": venta, "fechaActualizacion": day}


def _exchanges(*asks, age=60):
    return {f"ex{i}": {"totalAsk": ask, "time": NOW.timestamp() - age} for i, ask in enumerate(asks)}


def _responses():
    return {
        "dolarapi.com": [_ar("oficial", 1655), _ar("blue", 1705), _ar("bolsa", 1672.6), _ar("tarjeta", 2151.5)],
        "ve.dolarapi.com": [
            {"fuente": "oficial", "promedio": 947.4028, "fechaActualizacion": "2026-12-21T00:00:00-04:00"},
            {"fuente": "paralelo", "promedio": 1089.17, "fechaActualizacion": "2026-12-21T12:06:54.534Z"},
        ],
        "mx.dolarapi.com": {"fix": 19.9452, "fechaActualizacion": "2026-12-18T00:00:00.000Z"},
        "api.bitso.com": {"payload": {"bid": "20.00", "ask": "20.02", "created_at": "2026-12-21T12:59:00+00:00"}},
        "www.datos.gov.co": [
            {"valor": "3500.00", "vigenciadesde": "2026-12-22T00:00:00.000", "vigenciahasta": "2026-12-22T00:00:00.000"},
            {"valor": "3445.69", "vigenciadesde": "2026-12-19T00:00:00.000", "vigenciahasta": "2026-12-21T00:00:00.000"},
        ],
        "/api/usdt/ars/1": _exchanges(1752, 1764, 1770),
        "/api/usdt/ves/1": _exchanges(1090, 1092, 1097),
        "/api/usdt/mxn/1": _exchanges(19.98, 20.08, 20.12),
        "/api/usdt/cop/1": _exchanges(3410, 3419, 3450),
    }


def _snapshot(responses, now=NOW):
    def handler(request):
        key = request.url.path if request.url.host == "criptoya.com" else request.url.host
        body = responses.get(key)
        return httpx.Response(500) if body is None else httpx.Response(200, json=body)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_snapshot(client, now)
    return asyncio.run(run())


def _card(snapshot):
    return format_rates_card(snapshot, "https://t.me/x", "Dinero Latam")


def test_card_shows_all_four_countries():
    snapshot = _snapshot(_responses())
    card = _card(snapshot)
    assert "Dólar hoy · 21/12" in card
    assert "🇦🇷 Blue $1.705 · MEP $1.673 · Oficial $1.655\n" in card
    assert "🇻🇪 BCV Bs 947,40 · Paralelo Bs 1.089,17 (brecha 15%)\n" in card
    assert "🇲🇽 FIX $19,95 (18/12) · Mercado $20,01\n" in card          # не сьогоднішній курс — з датою
    assert "🇨🇴 TRM $3.445,69\n" in card              # завтрашній TRM ще не діє
    assert "🇦🇷 $1.764 · 🇻🇪 Bs 1.092,00 · 🇲🇽 $20,08 · 🇨🇴 $3.419,00" in card
    assert snapshot.missing == []


def test_failed_source_is_skipped_and_reported():
    responses = _responses()
    responses["ve.dolarapi.com"] = None
    responses["/api/usdt/cop/1"] = None
    snapshot = _snapshot(responses)
    card = _card(snapshot)
    assert "BCV Bs" not in card and "🇦🇷 Blue" in card
    assert snapshot.missing == ["🇻🇪 Venezuela: курс", "🇨🇴 Colombia: USDT"]


def test_changed_format_does_not_break_other_countries():
    responses = _responses()
    responses["www.datos.gov.co"] = [{"otro": 1}]
    responses["dolarapi.com"] = {"error": "x"}
    card = _card(_snapshot(responses))
    assert "TRM $" not in card and "Blue $" not in card and "FIX $19,95" in card


def test_no_card_when_every_source_fails():
    assert _card(_snapshot({})) is None


def test_too_old_quotes_are_dropped():
    responses = _responses()
    responses["mx.dolarapi.com"]["fechaActualizacion"] = "2026-12-10T00:00:00.000Z"
    assert "FIX" not in _card(_snapshot(responses))


def test_mixed_dates_are_marked_per_quote():
    responses = _responses()
    responses["dolarapi.com"][1] = _ar("blue", 1705, "2026-12-20T20:00:00.000Z")
    assert "Blue $1.705 (20/12) · MEP $1.673 · Oficial $1.655" in _card(_snapshot(responses))


def test_usdt_ignores_zero_outlier_and_stale_prices():
    exchanges = _exchanges(20, 20.1, 20.2, 26.1, 0)
    exchanges["old"] = {"totalAsk": 19, "time": NOW.timestamp() - 86400}
    assert usdt_price(exchanges, NOW) == 20.1


def test_usdt_needs_enough_exchanges():
    assert usdt_price(_exchanges(20, 20.1), NOW) is None
    assert usdt_price({}, NOW) is None


def test_format_number():
    assert format_number(1565.5) == "1.565,50"
    assert format_number(1705, 0) == "1.705"
