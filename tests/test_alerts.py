import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram.error import TelegramError

from bot import alerts, core
from bot.market import Quote, Snapshot
from bot.storage import Storage

START = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
CHANNEL, ADMIN = "@canal", 1


class FakeBot:
    def __init__(self):
        self.sent, self.fail = [], False

    async def send_message(self, chat, text, **kwargs):
        if self.fail:
            raise TelegramError("x")
        self.sent.append((chat, text))
        return SimpleNamespace(message_id=len(self.sent))

    def to(self, chat):
        return [text for target, text in self.sent if target == chat]


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = Storage(tmp_path / "t.db")
    cfg = SimpleNamespace(channel=CHANNEL, admin_id=ADMIN, channel_link="https://t.me/x", channel_name="DL",
                          timezone="UTC", daily_rates_enabled=True, daily_rates_time="13:00")
    s = core.Services(cfg=cfg, db=db, http=None)
    bot, rates = FakeBot(), {}

    async def fake_quotes(client, now):
        return {c: dict(rates.get(c, {})) for c in ("AR", "VE", "MX", "CO")}
    monkeypatch.setattr(alerts, "fetch_quotes", fake_quotes)

    def check(minutes, **values):
        for code, value in values.items():
            key = {"AR": "blue", "VE": "paralelo", "MX": "mercado", "CO": "trm"}[code]
            rates[code] = {key: Quote(key, value, date(2026, 12, 21))} if value else {}
        return asyncio.run(alerts.check_alerts(bot, s, START + timedelta(minutes=minutes)))
    yield SimpleNamespace(s=s, db=db, bot=bot, check=check, rates=rates)
    db.close()


def test_alert_after_confirmed_move(env):
    assert env.check(0, AR=1000) == 0          # перший запуск — лише запам'ятали
    assert env.check(10, AR=1019) == 0         # менше порога
    assert env.check(20, AR=1025) == 0         # чекаємо підтвердження
    assert env.check(30, AR=1025) == 1
    text = env.bot.to(CHANNEL)[0]
    assert "Dólar blue sube 2,5%" in text
    assert "Ahora: <b>$1.025</b>\nAntes: $1.000 (21/12)" in text
    assert env.check(40) == 0                  # новий відлік від 1025


def test_one_off_glitch_is_ignored(env):
    env.check(0, AR=1000)
    env.check(10, AR=1050)
    env.check(20, AR=1000)
    assert env.check(30, AR=1050) == 0
    assert env.bot.sent == []


def test_cooldown_is_per_country(env):
    env.check(0, AR=1000, MX=20)
    env.check(10, AR=1030)
    assert env.check(20) == 1
    env.check(30, AR=1070, MX=19.7)
    assert env.check(40) == 1                  # Мексика виходить, Аргентина чекає 3 години
    assert "Dólar baja 1,5%" in env.bot.to(CHANNEL)[1]
    env.check(210)
    assert env.check(220) == 1


@pytest.mark.parametrize("hour,quiet", [(3, False), (4, True), (11, True), (12, True), (13, False), (23, False)])
def test_quiet_hours_and_hour_before_card(env, hour, quiet):
    assert alerts.is_quiet(env.s, START.replace(hour=hour, minute=30)) is quiet


def test_hour_before_card_is_not_quiet_when_card_disabled(env):
    env.db.set("daily_rates_enabled", False)
    assert not alerts.is_quiet(env.s, START.replace(hour=12, minute=30))


def test_night_move_is_alerted_later_if_card_did_not_come(env):
    env.check(0, VE=1000)
    for minutes in (14 * 60, 14 * 60 + 10):    # 05:00 UTC
        assert env.check(minutes, VE=1050) == 0
    env.check(22 * 60 + 10)
    assert env.check(22 * 60 + 20) == 1


def test_suspicious_jump_goes_to_admin_once(env):
    env.check(0, AR=1000)
    for minutes in (10, 20, 30):
        assert env.check(minutes, AR=1700) == 0
    assert env.bot.to(CHANNEL) == []
    assert len(env.bot.to(ADMIN)) == 1


def test_failed_publication_is_retried(env):
    env.check(0, AR=1000)
    env.check(10, AR=1030)
    env.bot.fail = True
    assert env.check(20) == 0
    env.bot.fail = False
    assert env.check(30) == 1


def test_paused_and_disabled_send_nothing_but_keep_history(env):
    env.check(0, AR=1000)
    env.db.set("paused", True)
    env.check(10, AR=1030)
    env.check(20)
    env.db.set("paused", False)
    env.db.set("alerts_enabled", False)
    env.check(30)
    assert env.bot.sent == []
    rows = env.db.conn.execute("SELECT value FROM rates WHERE country = 'AR'").fetchall()
    assert [r["value"] for r in rows] == [1000, 1030]


def test_admin_hears_about_long_outage_once(env):
    for i in range(25):
        env.check(i * 10, AR=1000, VE=1000, MX=20, CO=None)
    assert len(env.bot.to(ADMIN)) == 1 and "Colombia" in env.bot.to(ADMIN)[0]


def test_custom_threshold(env):
    alerts.set_threshold(env.db, "AR", 5)
    env.check(0, AR=1000)
    env.check(10, AR=1040)
    assert env.check(20) == 0


def test_tomorrows_trm_is_announced_with_its_date(env):
    env.check(0, CO=3400)
    env.rates["CO"]["trm_next"] = Quote("TRM", 3450, date(2026, 12, 22))
    env.check(10)
    assert env.check(20) == 1
    assert "TRM sube 1,5%" in env.bot.sent[0][1] and "Desde el 22/12: <b>$3.450,00</b>" in env.bot.sent[0][1]


def test_published_card_resets_the_reference(env, monkeypatch):
    env.check(0, AR=1000)

    async def fake_snapshot(client):
        quotes = {"AR": {"blue": Quote("Blue", 1030, date(2026, 12, 21))}, "VE": {}, "MX": {}, "CO": {}}
        return Snapshot(START, quotes, {})
    monkeypatch.setattr(core, "fetch_snapshot", fake_snapshot)
    ok, _ = asyncio.run(core.publish_rates_card(env.bot, env.s))
    assert ok and core.rate_base(env.db, "AR")["value"] == 1030
    env.check(10, AR=1030)
    assert env.check(20) == 0
