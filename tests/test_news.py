import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from telegram.error import TelegramError

from bot import core, news, summary, writer
from bot.feeds import Candidate
from bot.market import COUNTRIES, Quote
from bot.storage import Storage
from bot.writer import Draft, WriterError, find_problems, numbers, write_news

NOW = datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc)
CHANNEL, ADMIN = "@canal", 1


def candidate(country="MX", title="Aumento de 10.5% al salario mínimo para 2027", description="Aplica desde enero."):
    return Candidate(1, "Expansión", title, f"https://x/{country}/{title[:5]}", description, country, NOW,
                     f"u{country}{title}", f"t{country}{title}")


def draft(**changes):
    data = dict(choice=1, headline="El salario mínimo subirá 10.5%", summary="Sube en 2027. Aplica desde enero.",
                impact="Podrías cobrar más si ganas el mínimo.")
    return Draft(**{**data, **changes})


class FakeLLM:
    """Віддає підготовлені відповіді по черзі; виняток — кидає."""

    def __init__(self, *replies, stop_reason="end_turn"):
        self.replies, self.prompts, self.stop_reason = list(replies), [], stop_reason
        self.messages = self

    async def parse(self, **kwargs):
        self.prompts.append(kwargs["messages"][0]["content"])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(stop_reason=self.stop_reason, parsed_output=reply,
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1))


class FakeBot:
    def __init__(self):
        self.sent, self.fail = [], False

    async def send_message(self, chat, text, **kwargs):
        if self.fail and chat == CHANNEL:
            raise TelegramError("x")
        self.sent.append((chat, text))
        return SimpleNamespace(message_id=100 + len(self.sent))

    def to(self, chat):
        return [text for target, text in self.sent if target == chat]


# ---------- перевірка тексту ----------

@pytest.mark.parametrize("a,b,same", [
    ("10.5%", "10,5 por ciento", True), ("US$1,234.50", "$1.234,5", True), ("12.152 millones", "12,152 millones", True),
    ("50 millones", "50 mil millones", False), ("10,5%", "105%", False), ("5%", "5", False),
])
def test_numbers(a, b, same):
    assert (numbers(a) == numbers(b)) is same


def test_clean_draft_passes():
    assert find_problems(draft(), candidate()) == []


@pytest.mark.parametrize("changes", [
    {"summary": "Sube 12% en 2027."}, {"impact": "Cobrarás el doble."}, {"impact": "Compra dólares ya."},
    {"impact": "Te recomendamos ahorrar."}, {"headline": ""}, {"summary": "x" * 500},
    {"summary": "Mira https://spam.com"}, {"summary": "Escribe a @estafa"}, {"summary": "La noticia señala que sube."},
])
def test_bad_draft_is_rejected(changes):
    assert find_problems(draft(**changes), candidate())


# ---------- запит до моделі ----------

def write(llm, *candidates):
    return asyncio.run(write_news(llm, "m", "México", list(candidates) or [candidate()]))


def test_model_gets_second_chance_with_the_reason():
    llm = FakeLLM(draft(summary="Sube 99%."), draft())
    picked, text = write(llm)
    assert text.headline == "El salario mínimo subirá 10.5%" and "99 %" in llm.prompts[1]


def test_two_bad_drafts_fail_but_keep_the_picked_news():
    second = candidate(title="Suben las tasas de interés del crédito")
    with pytest.raises(WriterError) as e:
        write(FakeLLM(*[draft(choice=2, summary="Sube 99%.")] * 2), candidate(), second)
    assert e.value.candidate is second


def test_model_may_find_nothing_useful():
    assert write(FakeLLM(draft(choice=0, headline="", summary="", impact=""))) is None


def test_refusal_and_api_errors_become_writer_errors():
    with pytest.raises(WriterError):
        write(FakeLLM(None, stop_reason="refusal"))
    with pytest.raises(WriterError):
        write(FakeLLM(anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x"))))


def test_real_sdk_request_and_response():
    """Справжній SDK з підставним сервером: перевіряє форму запиту й розбір відповіді."""
    seen = []

    def server(request):
        import json
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
            "content": [{"type": "thinking", "thinking": "", "signature": "s"},
                        {"type": "text", "text": draft().model_dump_json()}]})

    async def go():
        async with anthropic.AsyncAnthropic(
                api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(server))) as llm:
            return await write_news(llm, "claude-haiku-5-5", "México", [candidate()])
    _, text = asyncio.run(go())
    assert text == draft()
    assert seen[0]["output_config"]["effort"] == "medium" and "format" in seen[0]["output_config"]


# ---------- новина дня ----------

@pytest.fixture
def env(tmp_path, monkeypatch):
    db = Storage(tmp_path / "t.db")
    cfg = SimpleNamespace(channel=CHANNEL, admin_id=ADMIN, channel_link="https://t.me/x", channel_name="DL",
                          timezone="UTC", news_model="m", news_time="17:00", summary_time="23:00")
    s = core.Services(cfg=cfg, db=db, http=None)
    found = {c.code: [candidate(c.code)] for c in COUNTRIES}

    async def fake_collect(bot, s):
        return {code: [c for c in items if not db.is_published(c.url_key, c.title_key)]
                for code, items in found.items()}
    monkeypatch.setattr(news, "collect_candidates", fake_collect)
    bot = FakeBot()
    yield SimpleNamespace(s=s, db=db, bot=bot, found=found,
                          run=lambda days=0: asyncio.run(news.run_daily_news(bot, s, NOW + timedelta(days=days))))
    db.close()


def test_post_format(env):
    env.s.llm = FakeLLM(draft())
    assert env.run()
    assert env.bot.to(CHANNEL) == [
        "🇦🇷 <b>El salario mínimo subirá 10.5%</b>\n\nSube en 2027. Aplica desde enero.\n\n"
        "💡 <b>Para tu bolsillo:</b> Podrías cobrar más si ganas el mínimo.\n\n"
        'Fuente: <a href="https://x/AR/Aumen">Expansión</a>']
    assert env.bot.to(ADMIN) == []


def test_one_news_per_day_and_countries_rotate(env):
    env.s.llm = FakeLLM(*[draft()] * 4)
    for day in range(4):
        assert env.run(day)
        assert not env.run(day)
    assert [text[:2] for text in env.bot.to(CHANNEL)] == ["🇦🇷", "🇻🇪", "🇲🇽", "🇨🇴"]
    assert news.countries_in_turn(env.db)[0].code == "AR"


def test_country_without_useful_news_is_skipped(env):
    env.found["AR"] = []
    env.s.llm = FakeLLM(draft(choice=0), draft())
    env.run()
    assert env.bot.to(CHANNEL)[0].startswith("🇲🇽")


def test_no_useful_news_means_no_post(env):
    env.s.llm = FakeLLM(*[draft(choice=0)] * 4)
    assert not env.run()
    assert env.bot.sent == []


@pytest.mark.parametrize("llm", [None, FakeLLM(*[draft(summary="Sube 99%.")] * 2)])
def test_fallback_is_headline_and_link(env, llm):
    env.s.llm = llm
    assert env.run()
    assert env.bot.to(CHANNEL) == ["🇦🇷 <b>Aumento de 10.5% al salario mínimo para 2027</b>\n\n"
                                   'Fuente: <a href="https://x/AR/Aumen">Expansión</a>']
    assert len(env.bot.to(ADMIN)) == 1


def test_failed_publication_is_not_remembered(env):
    env.s.llm, env.bot.fail = FakeLLM(draft(), draft()), True
    assert not env.run()
    env.bot.fail = False
    assert env.run()


def test_model_text_is_escaped(env):
    env.s.llm = None
    env.found["AR"] = [candidate("AR", "Precios & <b>tarifas</b>")]
    env.run()
    assert "Precios &amp; &lt;b&gt;tarifas&lt;/b&gt;" in env.bot.to(CHANNEL)[0]


# ---------- підсумок дня ----------

EVENING = NOW.replace(hour=23)
TODAY = NOW.date()


def record(db, code, start_value, hours=30, gap=None):
    for step in range(hours * 6):
        if gap and gap[0] <= step / 6 < gap[1]:
            continue
        db.add_rate(code, start_value, EVENING - timedelta(hours=hours) + timedelta(minutes=10 * step))


def quotes(**values):
    result = {"AR": {}, "VE": {}, "MX": {}, "CO": {}}
    for code, value in values.items():
        key = {"AR": "blue", "VE": "paralelo", "MX": "mercado", "CO": "trm"}[code]
        result[code] = {key: Quote(key, value, TODAY)}
    return result


def test_summary_shows_daily_changes_and_news_link(env):
    record(env.db, "AR", 1000)
    record(env.db, "MX", 18)
    data = quotes(AR=1012, MX=18, CO=3400)
    data["CO"]["trm_next"] = Quote("TRM", 3366, TODAY + timedelta(days=1))
    env.db.set("news_last", {"country": "AR", "at": NOW.isoformat(), "message_id": 77})
    text = summary.format_summary(env.s, data, EVENING)
    assert "🇦🇷 Blue: <b>$1.012</b> · 🔺 1,2%" in text
    assert "🇲🇽 Dólar: <b>$18,00</b> · sin cambios" in text
    assert "🇨🇴 TRM (22/12): <b>$3.366,00</b> · 🔻 1,0%" in text
    assert "🇻🇪" not in text and "https://t.me/canal/77" in text


def test_summary_has_no_change_after_an_outage_or_on_first_day(env):
    record(env.db, "AR", 1000, gap=(10, 15))
    record(env.db, "MX", 18, hours=5)
    text = summary.format_summary(env.s, quotes(AR=1012, MX=18.5), EVENING)
    assert "%" not in text and "Variación" not in text


def test_summary_without_yesterdays_news_link(env):
    env.db.set("news_last", {"country": "AR", "at": (NOW - timedelta(days=1)).isoformat(), "message_id": 77})
    assert "Noticia" not in summary.format_summary(env.s, quotes(AR=1000), EVENING)
    assert summary.format_summary(env.s, quotes(), EVENING) is None


def test_published_summary_resets_the_alert_reference(env, monkeypatch):
    async def fake_quotes(client, now):
        return quotes(AR=1012)
    monkeypatch.setattr(summary, "fetch_quotes", fake_quotes)
    assert asyncio.run(summary.publish_summary(env.bot, env.s, EVENING))
    assert core.rate_base(env.db, "AR")["value"] == 1012
