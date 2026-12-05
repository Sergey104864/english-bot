"""Бот-тренажёр английского: 5 слов в день + тест.

Запуск: python bot.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import ClientSession, ClientTimeout, web
from dotenv import load_dotenv
from openai import AsyncOpenAI

import storage as db

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("english")

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID") or "0")
TZ = os.getenv("TZ", "Europe/Moscow")
SLOTS = [s.strip() for s in (os.getenv("SLOTS") or "10:00,14:00,16:00,18:00,21:00").split(",") if s.strip()]

OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/v1")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "deepseek/deepseek-v4.1-flash")

bot: Bot | None = None
client: AsyncOpenAI | None = None
dp = Dispatcher()

CYRILLIC = re.compile(r"[а-яё]", re.IGNORECASE)

# состояние теста в памяти: user_id -> {"queue": [...], "index": 0, "right": 0}
quiz_state: dict[int, dict] = {}


# ---------- карточка слова ----------
async def word_audio(word: str) -> str:
    """Берёт mp3 с произношением из открытого словаря, если он доступен."""
    url = f"https://api.dictionaryapi.dev/api/v2/entries/en/{word}"
    try:
        async with ClientSession(timeout=ClientTimeout(total=8)) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return ""
                data = await resp.json()
        for entry in data:
            for phonetic in entry.get("phonetics", []):
                if phonetic.get("audio"):
                    return phonetic["audio"]
    except Exception as exc:  # noqa: BLE001
        log.info("Озвучка недоступна для %s: %s", word, exc)
    return ""


def word_card(row) -> str:
    """Карточка слова: слово, транскрипция, перевод, пример с переводом."""
    lines = [f"<b>{row['word']}</b>", row["ipa"] or "", row["ru"]]

    example = row["example"] or ""
    keys = row.keys()
    example_ru = row["example_ru"] if "example_ru" in keys else ""

    if example:
        lines += ["", example]
        if example_ru:
            lines.append(f"<i>{example_ru}</i>")

    return "\n".join(line for line in lines if line != "")


async def send_word(chat_id: int, slot: str, with_quiz_button: bool = False) -> None:
    if bot is None:
        return
    today = date.today().isoformat()
    row = db.next_word(today)
    if row is None:
        await bot.send_message(chat_id, "Слова на сегодня закончились. До завтра!")
        return

    db.mark_sent(row["id"], today, slot)
    audio = await word_audio(row["word"])

    if audio:
        try:
            await bot.send_audio(chat_id, audio, caption=word_card(row))
        except Exception as exc:  # noqa: BLE001
            log.info("Аудио не отправилось, шлю текстом: %s", exc)
            await bot.send_message(chat_id, word_card(row))
    else:
        await bot.send_message(chat_id, word_card(row))

    if with_quiz_button:
        await bot.send_message(
            chat_id,
            "Проверим, что запомнилось?",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="Начать тест", callback_data="quiz")]]
            ),
        )


# ---------- тест ----------
def question_keyboard(word_row, options) -> InlineKeyboardMarkup:
    random.shuffle(options)
    rows = [
        [InlineKeyboardButton(text=opt["ru"], callback_data=f"a:{word_row['id']}:{opt['id']}")]
        for opt in options
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_question(user_id: int, chat_id: int) -> None:
    state = quiz_state.get(user_id)
    if not state or bot is None:
        return
    if state["index"] >= len(state["queue"]):
        asyncio.create_task(finish_quiz(user_id, chat_id))
        return

    row = state["queue"][state["index"]]
    options = [row] + db.distractors(row["id"], 3)
    state["current"] = row["id"]
    text = f"Вопрос {state['index'] + 1} из {len(state['queue'])}\n\nКак переводится «{row['word']}»?"
    asyncio.create_task(
        bot.send_message(chat_id, text, reply_markup=question_keyboard(row, options))
    )


async def finish_quiz(user_id: int, chat_id: int) -> None:
    state = quiz_state.pop(user_id, None)
    if not state or bot is None:
        return
    right = state["right"]
    total = len(state["queue"])
    streak = db.streak_days()
    await bot.send_message(
        chat_id,
        f"Тест закончен: {right} из {total}.\n"
        f"Дней подряд: {streak}.\n\n"
        "Слова, где ошибся, вернутся в следующие дни.",
    )


@dp.message(Command("quiz"))
async def cmd_quiz(message: types.Message) -> None:
    rows = db.quiz_words(5)
    if len(rows) < 2:
        await message.answer("Пока мало слов для теста — нужно хотя бы два.")
        return
    quiz_state[message.from_user.id] = {"queue": rows, "index": 0, "right": 0}
    build_question(message.from_user.id, message.chat.id)


@dp.callback_query(F.data == "quiz")
async def cb_quiz(callback: types.CallbackQuery) -> None:
    rows = db.quiz_words(5)
    quiz_state[callback.from_user.id] = {"queue": rows, "index": 0, "right": 0}
    await callback.message.edit_text("Начинаем.")
    build_question(callback.from_user.id, callback.message.chat.id)
    await callback.answer()


@dp.callback_query(F.data.startswith("a:"))
async def cb_answer(callback: types.CallbackQuery) -> None:
    _, raw_word, raw_choice = callback.data.split(":")
    word_id, choice = int(raw_word), int(raw_choice)
    state = quiz_state.get(callback.from_user.id)
    if not state:
        await callback.answer("Тест уже закончен", show_alert=True)
        return

    is_right = word_id == choice
    db.save_answer(word_id, is_right)
    if is_right:
        state["right"] += 1

    correct_ru = ""
    for opt in state.get("queue", []):
        if opt["id"] == word_id:
            correct_ru = opt["ru"]
            break

    await callback.message.edit_text(
        ("Верно! " if is_right else "Неверно. ") + f"«{correct_ru}»."
    )
    state["index"] += 1
    build_question(callback.from_user.id, callback.message.chat.id)
    await callback.answer()


# ---------- команды ----------
@dp.message(Command("start"))
async def cmd_start(message: types.Message) -> None:
    await message.answer(
        "Привет! Я помогаю учить английский.\n\n"
        f"Присылаю по слову в {', '.join(SLOTS)} — всего 5 слов в день.\n"
        "Вечером предлагаю короткий тест.\n\n"
        "Команды:\n"
        "/quiz — пройти тест сейчас\n"
        "/add слово перевод — добавить своё слово\n"
        "/stats — прогресс\n"
        "/now — получить слово сразу\n"
        "/tr текст — перевести\n\n"
        "А если просто напишешь текст — переведу: английский на русский, русский на английский."
    )


@dp.message(Command("now"))
async def cmd_now(message: types.Message) -> None:
    await send_word(message.chat.id, "manual")


@dp.message(Command("add"))
async def cmd_add(message: types.Message, command: CommandObject) -> None:
    args = (command.args or "").strip()
    if not args or " " not in args:
        await message.answer("Формат: /add word перевод\nНапример: /add deadline дедлайн")
        return

    word, ru = args.split(" ", 1)
    if db.add_word(word, ru.strip()):
        audio = await word_audio(word)
        text = f"Добавил: {word} — {ru.strip()}"
        if audio:
            try:
                await message.answer_audio(audio, caption=text)
                return
            except Exception:  # noqa: BLE001
                pass
        await message.answer(text)
    else:
        await message.answer("Такое слово уже есть.")


@dp.message(Command("stats"))
async def cmd_stats(message: types.Message) -> None:
    data = db.stats()
    percent = round(data["right"] / data["answered"] * 100) if data["answered"] else 0
    await message.answer(
        f"Слов в словаре: {data['total']}\n"
        f"Выучено (2 верных ответа): {data['learned']}\n"
        f"Слабых (ошибок больше): {data['weak']}\n"
        f"Ответов в тестах: {data['answered']} · верных {percent}%\n"
        f"Дней подряд: {db.streak_days()}"
    )


# ---------- перевод ----------
async def translate(text: str) -> str:
    """Переводит текст: русский → английский, английский → русский."""
    if client is None:
        return "Перевод не настроен: добавьте OPENAI_API_KEY в переменные."

    text = text.strip()
    to_english = bool(CYRILLIC.search(text))
    target = "английский" if to_english else "русский"
    one_word = len(text.split()) == 1 and not to_english

    if one_word:
        instruction = (
            "Пользователь прислал одно английское слово. Ответь строго в таком формате, "
            "без лишних слов:\n"
            "слово — перевод\n"
            "/транскрипция/\n"
            "пример на английском — перевод примера"
        )
    else:
        instruction = (
            f"Переведи текст на {target} язык. Ответь только переводом, "
            "без пояснений и без исходного текста."
        )

    response = await client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": instruction},
            {"role": "user", "content": text},
        ],
        timeout=30,
    )
    return (response.choices[0].message.content or "").strip() or "Не получилось перевести."


@dp.message(Command("tr"))
async def cmd_translate(message: types.Message, command: CommandObject) -> None:
    args = (command.args or "").strip()
    if not args:
        await message.answer(
            "Пришли текст для перевода:\n"
            "/tr hello, how are you?\n\n"
            "Или просто напиши сообщение — переведу автоматически."
        )
        return

    try:
        await message.answer(await translate(args))
    except Exception as exc:  # noqa: BLE001
        log.warning("Ошибка перевода: %s", exc)
        await message.answer("Не получилось перевести, попробуйте ещё раз.")


@dp.message(F.text)
async def free_text(message: types.Message) -> None:
    """Любой текст без команды — переводим."""
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return

    try:
        await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")
    except Exception:  # noqa: BLE001
        pass

    try:
        await message.answer(await translate(text))
    except Exception as exc:  # noqa: BLE001
        log.warning("Ошибка перевода: %s", exc)
        await message.answer("Не получилось перевести, попробуйте ещё раз.")


# ---------- расписание ----------
async def scheduler() -> None:
    tz = ZoneInfo(TZ)
    while True:
        try:
            now = datetime.now(tz)
            slot = now.strftime("%H:%M")
            today = now.date().isoformat()

            if slot in SLOTS and ADMIN_ID and not db.slot_sent(today, slot):
                await send_word(ADMIN_ID, slot, with_quiz_button=(slot == SLOTS[-1]))
                log.info("Отправлено слово в %s", slot)
        except Exception as exc:  # noqa: BLE001
            log.warning("Ошибка расписания: %s", exc)

        await asyncio.sleep(20)


# ---------- запуск ----------
async def web_server() -> None:
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/", health)
    app.router.add_get("/healthz", health)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "8080"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Веб-сервер на порту %s", port)


def build_session() -> AiohttpSession:
    proxy_url = (os.getenv("HTTPS_PROXY") or "").strip()
    if proxy_url.startswith("socks5h://"):
        proxy_url = proxy_url.replace("socks5h://", "socks5://", 1)
    return AiohttpSession(proxy=proxy_url) if proxy_url else AiohttpSession()


async def main() -> None:
    global bot, client

    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан")

    if OPENAI_API_KEY:
        client = AsyncOpenAI(
            api_key=OPENAI_API_KEY,
            base_url=OPENAI_BASE_URL,
            timeout=30,
            max_retries=1,
        )
    else:
        log.warning("OPENAI_API_KEY не задан — перевод выключен")

    db.init_db()
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        session=build_session(),
    )

    log.info("Бот-тренажёр запущен, слоты: %s", ", ".join(SLOTS))
    asyncio.create_task(web_server())
    asyncio.create_task(scheduler())

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as exc:
        log.info("Остановка: %s", exc or "signal")
