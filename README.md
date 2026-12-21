# dinerolatam-bot

Telegram-бот каналу [Dinero Latam](https://t.me/dinerolatam) про долар і USDT в Аргентині,
Венесуелі, Мексиці та Колумбії. Керування — через меню на inline-кнопках у приватному чаті з ботом.

| Час (UTC) | Пост |
|---|---|
| 13:00 | картка з курсами долара й USDT |
| 17:00 | одна новина про гроші, країни чергуються |
| 23:00 | підсумок дня: чотири курси, зміна за добу, посилання на новину |
| протягом дня | алерти при помітному русі курсу |

### Як з'являється новина дня

Бот збирає RSS за останню добу, лишає новини про гроші з чотирьох країн і бере країну, чия черга.
Claude вибирає найкориснішу новину й переказує її, маючи лише заголовок та опис. Текст не виходить,
якщо в ньому є число, якого немає в джерелі, порада купувати чи продавати або посилання: модель
отримує другу спробу, а потім бот публікує просто заголовок із посиланням. Так само він робить,
коли API не відповідає або ключа немає. Якщо вартої новини немає, поста немає. Перевірка чисел не
ловить змістових неточностей без цифр, тому тексти варто час від часу переглядати.

## Локальний запуск

```bash
py -3.11 -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
copy .env.example .env      # заповни TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL, ADMIN_USER_ID, ANTHROPIC_API_KEY
.venv\Scripts\python main.py
```

Перевірити, що бот опублікував би просто зараз, без Telegram і без змін в історії
(з ключем робить один платний запит до Claude, частки цента):

```bash
.venv\Scripts\python main.py --dry-run
```

Тести:

```bash
.venv\Scripts\python -m pytest
```

> ⚠️ Один токен — один процес. Якщо бот уже працює на Railway, локальний запуск з тим самим
> токеном отримає `409 Conflict`. Для експериментів створи окремого тестового бота в
> @BotFather і тестовий канал.

## Деплой на Railway

1. Variables: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL`, `ADMIN_USER_ID`, `ANTHROPIC_API_KEY` (решта — див. `.env.example`).
2. **Підключи Volume** (Settings → Volumes, напр. mount path `/data`). Бот сам підхоплює
   `RAILWAY_VOLUME_MOUNT_PATH` і зберігає там `bot.db` та `bot.log`. Без Volume база
   стирається при кожному деплої.
3. Start command з `Procfile`: `python main.py`.

## Структура

| Файл | Що робить |
|---|---|
| `main.py` | точка входу, `--dry-run` |
| `bot/config.py` | змінні середовища |
| `bot/log.py` | логування в stdout і файл, токен і ключ вирізаються |
| `bot/storage.py` | SQLite: джерела, історія, налаштування, статистика; міграція з JSON v6 |
| `bot/feeds.py` | завантаження RSS, дедуплікація, кандидати на публікацію |
| `bot/formatting.py` | фільтр новин про гроші, визначення країни, очищення тексту |
| `bot/market.py` | курси (dolarapi.com, bitso.com, datos.gov.co), USDT (criptoya.com), ранкова картка, інфляція (World Bank) |
| `bot/core.py` | публікація в канал, ранкова картка, планувальник |
| `bot/news.py` | новина дня: збір, черга країн, публікація |
| `bot/writer.py` | переказ через Claude і перевірка тексту |
| `bot/summary.py` | вечірній підсумок |
| `bot/alerts.py` | алерти при русі курсу: кожні 10 хв, пороги за країнами |
| `bot/handlers.py` | меню та команди |
| `rss_sources.json` | набір джерел із країнами; щоб зміни потрапили в наявну базу, збільш `version` |

## Команди адміна

`/menu` · `/stats` · `/sources` · `/addsource` · `/latest` · `/news` · `/summary` · `/verifysources` ·
`/rates` · `/inflation` · `/pause` · `/resume` · `/setratestime ГГ:ХХ` ·
`/setnewstime ГГ:ХХ` · `/setsummarytime ГГ:ХХ` · `/alerts` · `/setalert AR 2.5` · `/clearstats` · `/ping` · `/restart` · `/cancel`
