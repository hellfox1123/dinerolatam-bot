# 📦 main.py - Бот для DineroLatam v7.0
# Точка входу. Логіка розкладена по модулях у папці bot/:
#   config.py     — змінні середовища
#   log.py        — логування (stdout + файл, токен і ключ вирізаються)
#   storage.py    — SQLite: джерела, історія, налаштування, статистика
#   feeds.py      — завантаження RSS, дедуплікація, кандидати
#   formatting.py — фільтр новин про гроші, визначення країни, очищення тексту
#   market.py     — курси валют, долари Аргентини, інфляція
#   core.py       — публікація в канал, ранкова картка, планувальник
#   news.py       — новина дня
#   writer.py     — переказ новини через Claude і перевірка тексту
#   summary.py    — вечірній підсумок
#   alerts.py     — алерти при русі курсу
#   handlers.py   — меню на кнопках і команди
#
# Запуск:            python main.py
# Перевірка без Telegram (нічого не публікує):  python main.py --dry-run

import argparse
import asyncio
import logging
import os
import sys
import tempfile
from pathlib import Path

from telegram import Update
from telegram.ext import AIORateLimiter, Application

from bot import __version__
from bot.alerts import schedule_alerts
from bot.config import PROJECT_DIR, load_config
from bot.core import Services, schedule_daily_rates
from bot.feeds import new_http_client, normalize_url, title_key
from bot.handlers import register_handlers
from bot.log import setup_logging
from bot.market import build_inflation_post, build_rates_post
from bot.news import collect_candidates, prepare_news, schedule_news
from bot.storage import Storage
from bot.summary import build_summary, schedule_summary
from bot.writer import new_llm_client

SEED_FILE = PROJECT_DIR / "rss_sources.json"


def open_storage(cfg):
    db = Storage(cfg.data_dir / "bot.db")
    # Старі JSON-файли v6 лежали в робочій папці — переносимо їх у базу при першому запуску
    db.bootstrap(SEED_FILE, Path.cwd(), normalize_url, title_key)
    return db


def run_bot():
    cfg = load_config()
    setup_logging(secrets=[cfg.token, cfg.anthropic_key], log_file=cfg.data_dir / "bot.log")

    logging.info("=" * 60)
    logging.info(f"💰 DINEROLATAM RSS BOT v{__version__}")
    logging.info("=" * 60)
    if cfg.on_railway_without_volume:
        logging.warning("⚠️ Railway Volume не підключено: база в контейнері зітреться при наступному "
                        "деплої, і бот може повторно опублікувати старі новини. Підключи Volume "
                        "(Settings → Volumes) — шлях підхопиться автоматично.")

    db = open_storage(cfg)

    async def post_init(app):
        app.bot_data["svc"] = Services(cfg=cfg, db=db, http=new_http_client(),
                                       llm=new_llm_client(cfg.anthropic_key))
        s = app.bot_data["svc"]
        schedule_daily_rates(app)
        schedule_news(app)
        schedule_summary(app)
        schedule_alerts(app)
        logging.info(f"✅ Бот запущено! Канал: {cfg.channel} · джерел: {len(db.list_sources())} · "
                     f"історія: {db.history_count()} · пауза: {s.paused} · картка "
                     f"{s.daily_rates_time if s.daily_rates_enabled else 'вимк.'}, новина "
                     f"{s.news_time if s.news_enabled else 'вимк.'}, підсумок "
                     f"{s.summary_time if s.summary_enabled else 'вимк.'} ({cfg.timezone})")
        if s.llm is None:
            logging.warning("⚠️ ANTHROPIC_API_KEY не задано: новина виходитиме лише заголовком із посиланням")

    async def post_shutdown(app):
        s = app.bot_data.get("svc")
        if s:
            await s.http.aclose()
            if s.llm:
                await s.llm.close()
        db.close()

    app = (
        Application.builder()
        .token(cfg.token)
        .rate_limiter(AIORateLimiter(max_retries=3))   # автоматично чекає retry_after при 429
        .concurrent_updates(True)                      # меню відповідає навіть під час перевірки новин
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    register_handlers(app, cfg.admin_id)
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])

    if app.bot_data.get("restart_requested"):
        logging.info("🔄 Перезапуск процесу...")
        os.execv(sys.executable, [sys.executable] + sys.argv)


class _NoTelegram:
    """Замість бота в --dry-run: нічого не надсилає."""

    async def send_message(self, chat, text, **kwargs):
        print(f"[повідомлення адміну] {text}")


async def dry_run():
    """Друкує пости, які були б опубліковані зараз. Нічого не надсилає і працює
    з тимчасовою копією бази. Переказ новини — справжній платний запит до Claude (частки цента)."""
    cfg = load_config(require_telegram=False)
    setup_logging(secrets=[cfg.token, cfg.anthropic_key])
    with tempfile.TemporaryDirectory() as tmp:
        db = Storage(Path(tmp) / "dry.db")
        real_db_path = cfg.data_dir / "bot.db"
        if real_db_path.exists():
            real_db = Storage(real_db_path)
            real_db.conn.backup(db.conn)
            real_db.close()
        db.bootstrap(SEED_FILE, Path(tmp), normalize_url, title_key)

        async with new_http_client() as http:
            s = Services(cfg=cfg, db=db, http=http, llm=new_llm_client(cfg.anthropic_key))
            print("\n===== КАНДИДАТИ =====")
            for code, items in (await collect_candidates(_NoTelegram(), s)).items():
                print(f"{code}: {len(items)}")
                for item in items:
                    print(f"   {item.source_name}: {item.title}")
            print("\n===== НОВИНА ДНЯ =====")
            post = await prepare_news(_NoTelegram(), s)
            print(post.text if post else "Вартої новини немає")
            if post and post.problem:
                print(f"[без переказу: {post.problem}]")
            print("\n===== КУРСИ =====")
            print(await build_rates_post(http, cfg.channel_link, cfg.channel_name))
            print("\n===== ПІДСУМОК ДНЯ =====")
            print((await build_summary(s))[0])
            print("\n===== ІНФЛЯЦІЯ =====")
            print(await build_inflation_post(http, cfg.channel_link, cfg.channel_name))
            if s.llm:
                await s.llm.close()
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DineroLatam Telegram bot")
    parser.add_argument("--dry-run", action="store_true",
                        help="показати, що бот опублікував би зараз, нічого не надсилаючи")
    args = parser.parse_args()

    if args.dry_run:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        asyncio.run(dry_run())
    else:
        run_bot()
