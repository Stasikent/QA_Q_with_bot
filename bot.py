import aiosqlite
import asyncio
import json
import logging
import os
import html
from datetime import datetime, timezone, timedelta
from typing import Optional

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters.command import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from aiogram.client.default import DefaultBotProperties
from aiogram.types import FSInputFile
from dotenv import load_dotenv
from quiz_data import quiz_data  # вопросы/ответы/ресурсы лежат отдельно

# ============================ НАСТРОЙКИ И ЛОГИ ============================
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
load_dotenv()

API_TOKEN = os.getenv("BOT_TOKEN")
if not API_TOKEN:
    raise RuntimeError("BOT_TOKEN не найден. Создайте .env и задайте BOT_TOKEN=...")

DB_NAME = 'quiz_bot.db'
TOTAL_Q = len(quiz_data)

# лимит из ENV, но фактически берётся из БД (quiz_config), ENV — значение по умолчанию
ENV_DEFAULT_LIMIT = int(os.getenv("MAX_ATTEMPTS_PER_DAY", "3"))
MAX_LIMIT_HARD = 50  # верхняя защита

def _parse_admin_ids(s: Optional[str]) -> set[int]:
    if not s:
        return set()
    out = set()
    for part in s.split(','):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            logging.warning("ADMIN_IDS: пропущено некорректное значение: %s", part)
    return out

ADMIN_IDS = _parse_admin_ids(os.getenv("ADMIN_IDS"))

# ============================ БОТ/ДИСПЕТЧЕР ============================
bot = Bot(token=API_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()

# ============================ ХЕЛПЕРЫ ============================
def generate_options_keyboard(answer_options):
    builder = InlineKeyboardBuilder()
    for idx, option in enumerate(answer_options):
        builder.add(types.InlineKeyboardButton(text=option, callback_data=f"ans:{idx}"))
    builder.adjust(1)
    return builder.as_markup()

def display_name_from(user: types.User) -> str:
    if user.username:
        return f"@{user.username}"
    full = (user.full_name or "").strip()
    return full if full else str(user.id)

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def month_bounds_utc(dt: Optional[datetime] = None):
    if dt is None:
        dt = datetime.now(timezone.utc)
    start = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end

def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS

# ============================ CALLBACK: ответ пользователя ============================
@dp.callback_query(F.data.startswith("ans:"))
async def handle_answer(callback: types.CallbackQuery):
    user = callback.from_user
    user_id = user.id

    # 1) убрать кнопки
    try:
        await callback.bot.edit_message_reply_markup(
            chat_id=user_id,
            message_id=callback.message.message_id,
            reply_markup=None
        )
    except Exception:
        pass

    # 2) выбранный индекс
    try:
        chosen_idx = int(callback.data.split(":", 1)[1])
    except Exception:
        await callback.message.answer("Не удалось распознать ответ. Попробуйте /quiz")
        return

    current_q = await get_quiz_index(user_id)
    if current_q >= TOTAL_Q:
        final_score = await get_score(user_id)
        await callback.message.answer(
            f"Квиз уже завершён.\nВаш результат: <b>{final_score}</b> из <b>{TOTAL_Q}</b>."
        )
        return

    q = quiz_data[current_q]
    opts = q['options']
    if not (0 <= chosen_idx < len(opts)):
        await callback.message.answer("Ответ вне диапазона. Попробуйте /quiz")
        return

    chosen_text = opts[chosen_idx]
    correct_idx = q['correct_option']
    correct_text = opts[correct_idx]

    # 3) вывести выбранный ответ
    await callback.message.answer(f"Ваш ответ: <b>{chosen_text}</b>")

    # 4) проверка/счёт и фиксация ошибки
    if chosen_idx == correct_idx:
        await callback.message.answer("Верно! ✅")
        curr_score = await get_score(user_id)
        await update_score(user_id, curr_score + 1)
    else:
        await callback.message.answer(f"Неправильно. Правильный ответ: <b>{correct_text}</b> ❌")
        wrong = await get_wrong_list(user_id)
        wrong.append(current_q)  # запоминаем индекс вопроса
        await update_wrong_list(user_id, wrong)

    # 5) перейти дальше/финал
    current_q += 1
    await update_quiz_index(user_id, current_q)

    if current_q < TOTAL_Q:
        await get_question(callback.message, user_id)
    else:
        final_score = await get_score(user_id)
        # сохранить итоги
        await upsert_last_result(
            user_id=user_id,
            display_name=display_name_from(user),
            last_score=final_score,
            total=TOTAL_Q
        )
        await insert_attempt(
            user_id=user_id,
            display_name=display_name_from(user),
            score=final_score,
            total=TOTAL_Q
        )
        limit = await get_current_limit()
        left = limit - await attempts_count_today(user_id)
        await callback.message.answer(
            f"Это был последний вопрос. Квиз завершен!\n"
            f"Ваш результат: <b>{final_score}</b> из <b>{TOTAL_Q}</b> 🎉\n\n"
            f"Команды:\n"
            f"/my — мой последний результат\n"
            f"/history — мои последние попытки\n"
            f"/stats — топ по последним результатам\n"
            f"/stats_month — топ за текущий месяц (лучшие попытки)\n"
            f"/export_my — экспорт моих попыток в CSV\n"
            f"/export_all — (админ) экспорт всех попыток в CSV\n"
            f"/export_db — (админ) выгрузка базы данных\n"
            f"/setlimit N — (админ) задать лимит\n"
            f"/broadcast текст — (админ) рассылка\n\n"
            f"Осталось попыток сегодня: <b>{max(left, 0)}</b> / {limit}"
        )
        # отправить материалы по ошибочным темам
        await send_remedial_links(callback.message, user_id)

# ============================ КОМАНДЫ (для всех) ============================
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    kb = ReplyKeyboardBuilder()
    kb.add(types.KeyboardButton(text="Начать игру"))
    await message.answer(
        "Добро пожаловать в квиз! 🎯\n"
        "Команды:\n"
        "/quiz — начать игру\n"
        "/my — мой результат\n"
        "/history — мои попытки\n"
        "/stats — топ по последним результатам\n"
        "/stats_month — топ за текущий месяц\n"
        "/export_my — экспорт моих попыток (CSV)\n"
        "Админ: /admin",
        reply_markup=kb.as_markup(resize_keyboard=True)
    )

@dp.message(F.text == "Начать игру")
@dp.message(Command("quiz"))
async def cmd_quiz(message: types.Message):
    user_id = message.from_user.id
    # проверка дневного лимита
    limit = await get_current_limit()
    count_today = await attempts_count_today(user_id)
    if count_today >= limit:
        await message.answer(
            f"Лимит попыток на сегодня исчерпан ({limit}). Попробуйте завтра.\n"
            f"Подсказка: /stats, /stats_month, /history, /export_my"
        )
        return
    await message.answer("Давайте начнем квиз!")
    await new_quiz(message)

@dp.message(Command("my"))
async def cmd_my(message: types.Message):
    res = await get_last_result(message.from_user.id)
    if res is None:
        await message.answer("Пока нет сохранённых результатов. Нажмите «Начать игру» или /quiz.")
        return
    last_score, total, updated_at, _ = res
    dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00")).astimezone()
    limit = await get_current_limit()
    left = limit - await attempts_count_today(message.from_user.id)
    await message.answer(
        f"Ваш последний результат: <b>{last_score}</b> из <b>{total}</b>\n"
        f"Обновлено: {dt:%d.%m.%Y %H:%M}\n"
        f"Осталось попыток сегодня: <b>{max(left, 0)}</b> / {limit}"
    )

@dp.message(Command("history"))
async def cmd_history(message: types.Message):
    rows = await get_attempts_by_user(message.from_user.id, limit=10)
    if not rows:
        await message.answer("История пуста. Сыграйте: /quiz")
        return
    lines = []
    for i, (score, total, finished_at) in enumerate(rows, start=1):
        dt = datetime.fromisoformat(finished_at.replace("Z", "+00:00")).astimezone()
        lines.append(f"{i}. {dt:%d.%m.%Y %H:%M} — <b>{score}</b> / {total}")
    await message.answer("Ваши последние попытки:\n" + "\n".join(lines))

@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    top = await get_leaderboard_last_results(limit=10)
    if not top:
        await message.answer("Статистика пока пуста. Сыграйте: /quiz")
        return
    lines = []
    medals = ["🥇", "🥈", "🥉"]
    for i, row in enumerate(top, start=1):
        user_id, name, last_score, total, _ = row
        badge = medals[i-1] if i <= 3 else f"{i}."
        name_disp = name or str(user_id)
        lines.append(f"{badge} {name_disp}: <b>{last_score}</b> / {total}")
    rank = await get_rank_last_results(message.from_user.id)
    if rank is not None:
        me = await get_last_result(message.from_user.id)
        if me:
            last_score, total, _, _ = me
            lines.append(f"\nВаше место: <b>#{rank}</b> — {display_name_from(message.from_user)}: <b>{last_score}</b> / {total}")
    await message.answer("Топ по последним результатам:\n" + "\n".join(lines))

@dp.message(Command("stats_month"))
async def cmd_stats_month(message: types.Message):
    start, end = month_bounds_utc()
    rows = await get_monthly_best_leaderboard(
        start.isoformat().replace("+00:00", "Z"),
        end.isoformat().replace("+00:00", "Z"),
        limit=10
    )
    if not rows:
        await message.answer("За текущий месяц пока нет результатов. Сыграйте: /quiz")
        return
    lines = []
    medals = ["🥇", "🥈", "🥉"]
    for i, (user_id, name, best_score, total) in enumerate(rows, start=1):
        badge = medals[i-1] if i <= 3 else f"{i}."
        name_disp = name or str(user_id)
        lines.append(f"{badge} {name_disp}: <b>{best_score}</b> / {total}")
    my_rank = await get_monthly_rank(
        message.from_user.id,
        start.isoformat().replace("+00:00", "Z"),
        end.isoformat().replace("+00:00", "Z")
    )
    if my_rank is not None:
        best = await get_user_best_in_range(
            message.from_user.id,
            start.isoformat().replace("+00:00", "Z"),
            end.isoformat().replace("+00:00", "Z")
        )
        if best:
            best_score, total = best
            lines.append(f"\nВаше место: <b>#{my_rank}</b> — {display_name_from(message.from_user)}: <b>{best_score}</b> / {total}")
    await message.answer("Топ за текущий месяц (лучшие попытки):\n" + "\n".join(lines))

@dp.message(Command("export_my"))
async def cmd_export_my(message: types.Message):
    path = f"attempts_user_{message.from_user.id}.csv"
    await export_user_attempts_csv(message.from_user.id, path)
    await message.answer_document(FSInputFile(path), caption="Ваши попытки (CSV)")

# ============================ КОМАНДЫ АДМИНА ============================
@dp.message(Command("admin"))
async def cmd_admin(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    users_count = await count_users()
    limit = await get_current_limit()
    await message.answer(
        "<b>Админ-панель</b>\n\n"
        f"Игроков в базе: <b>{users_count}</b>\n"
        f"Лимит попыток/день: <b>{limit}</b>\n\n"
        "Команды:\n"
        "/setlimit N — задать лимит в сутки (1–50)\n"
        "/export_all — экспорт всех попыток в CSV\n"
        "/export_db — выгрузка базы данных (SQLite)\n"
        "/users — количество игроков\n"
        "/broadcast текст — рассылка всем пользователям"
    )

@dp.message(Command("export_all"))
async def cmd_export_all(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    path = "attempts_all.csv"
    await export_all_attempts_csv(path)
    await message.answer_document(FSInputFile(path), caption="Все попытки (CSV)")

@dp.message(Command("export_db"))
async def cmd_export_db(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    if not os.path.exists(DB_NAME):
        await message.answer("Файл базы данных отсутствует.")
        return
    await message.answer_document(FSInputFile(DB_NAME), caption="База данных (SQLite)")

@dp.message(Command("users"))
async def cmd_users(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    users_count = await count_users()
    await message.answer(f"Уникальных игроков: <b>{users_count}</b>")

@dp.message(Command("setlimit"))
async def cmd_setlimit(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    parts = message.text.strip().split()
    if len(parts) != 2:
        await message.answer("Использование: /setlimit N  (например, /setlimit 5)")
        return
    try:
        value = int(parts[1])
    except ValueError:
        await message.answer("N должно быть числом.")
        return
    if not (1 <= value <= MAX_LIMIT_HARD):
        await message.answer(f"N должно быть в диапазоне 1–{MAX_LIMIT_HARD}.")
        return
    await set_current_limit(value)
    await message.answer(f"Лимит попыток в сутки установлен на <b>{value}</b>.")

@dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    text = message.text.partition(" ")[2].strip()
    if not text:
        await message.answer("Использование: /broadcast текст сообщения")
        return
    user_ids = set(await get_all_known_user_ids())
    if not user_ids:
        await message.answer("Нет получателей для рассылки.")
        return
    sent, fail = 0, 0
    for uid in user_ids:
        try:
            await bot.send_message(uid, f"📣 Сообщение от администратора:\n\n{text}")
            sent += 1
            await asyncio.sleep(0.03)
        except Exception:
            fail += 1
    await message.answer(f"Рассылка завершена. Успешно: <b>{sent}</b>, ошибки: <b>{fail}</b>.")

# ============================ ЛОГИКА КВИЗА ============================
async def get_question(message: types.Message, user_id: int):
    current_q = await get_quiz_index(user_id)
    if current_q >= TOTAL_Q:
        final_score = await get_score(user_id)
        await message.answer(
            f"Это был последний вопрос. Квиз завершен!\nВаш результат: <b>{final_score}</b> из <b>{TOTAL_Q}</b>."
        )
        return
    q = quiz_data[current_q]
    kb = generate_options_keyboard(q['options'])
    await message.answer(q['question'], reply_markup=kb)

async def new_quiz(message: types.Message):
    user_id = message.from_user.id
    await update_quiz_index(user_id, 0)
    await update_score(user_id, 0)
    await update_wrong_list(user_id, [])  # сбрасываем список ошибок
    await message.answer("Вопрос 1:")
    await get_question(message, user_id)

# ============================ БД: состояние игры (quiz_state) ============================
async def get_quiz_index(user_id: int) -> int:
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute('SELECT question_index FROM quiz_state WHERE user_id = ?', (user_id,)) as c:
            row = await c.fetchone()
            return row[0] if row is not None else 0

async def update_quiz_index(user_id: int, index: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            'INSERT INTO quiz_state (user_id, question_index, score, wrong_json) '
            'VALUES (?, ?, COALESCE((SELECT score FROM quiz_state WHERE user_id = ?), 0), '
            '        COALESCE((SELECT wrong_json FROM quiz_state WHERE user_id = ?), "[]")) '
            'ON CONFLICT(user_id) DO UPDATE SET question_index=excluded.question_index',
            (user_id, index, user_id, user_id)
        )
        await db.commit()

async def get_score(user_id: int) -> int:
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute('SELECT score FROM quiz_state WHERE user_id = ?', (user_id,)) as c:
            row = await c.fetchone()
            return row[0] if row is not None else 0

async def update_score(user_id: int, score: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            'INSERT INTO quiz_state (user_id, question_index, score, wrong_json) '
            'VALUES (?, COALESCE((SELECT question_index FROM quiz_state WHERE user_id = ?), 0), ?, '
            '        COALESCE((SELECT wrong_json FROM quiz_state WHERE user_id = ?), "[]")) '
            'ON CONFLICT(user_id) DO UPDATE SET score=excluded.score',
            (user_id, user_id, score, user_id)
        )
        await db.commit()

async def get_wrong_list(user_id: int) -> list[int]:
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute('SELECT wrong_json FROM quiz_state WHERE user_id = ?', (user_id,)) as c:
            row = await c.fetchone()
            if not row or not row[0]:
                return []
            try:
                return list(map(int, json.loads(row[0])))
            except Exception:
                return []

async def update_wrong_list(user_id: int, wrong_list: list[int]):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            'INSERT INTO quiz_state (user_id, question_index, score, wrong_json) '
            'VALUES (?, COALESCE((SELECT question_index FROM quiz_state WHERE user_id = ?), 0), '
            '        COALESCE((SELECT score FROM quiz_state WHERE user_id = ?), 0), ?) '
            'ON CONFLICT(user_id) DO UPDATE SET wrong_json=excluded.wrong_json',
            (user_id, user_id, user_id, json.dumps(wrong_list, ensure_ascii=False))
        )
        await db.commit()

# ============================ БД: последние результаты (quiz_result) ============================
async def upsert_last_result(user_id: int, display_name: str, last_score: int, total: int):
    updated_at = utc_now_iso()
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            '''INSERT INTO quiz_result (user_id, display_name, last_score, total, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                 display_name=excluded.display_name,
                 last_score=excluded.last_score,
                 total=excluded.total,
                 updated_at=excluded.updated_at''',
            (user_id, display_name, last_score, total, updated_at)
        )
        await db.commit()

async def get_last_result(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            'SELECT last_score, total, updated_at, display_name FROM quiz_result WHERE user_id = ?',
            (user_id,)
        ) as c:
            return await c.fetchone()

async def get_leaderboard_last_results(limit: int = 10):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            '''SELECT user_id, display_name, last_score, total, updated_at
               FROM quiz_result
               ORDER BY last_score DESC, updated_at DESC
               LIMIT ?''',
            (limit,)
        ) as c:
            return await c.fetchall()

async def get_rank_last_results(user_id: int) -> Optional[int]:
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            '''WITH my AS (SELECT last_score, updated_at FROM quiz_result WHERE user_id = ?)
               SELECT 1 + (
                 SELECT COUNT(*) FROM quiz_result, my
                 WHERE (quiz_result.last_score > my.last_score)
                    OR (quiz_result.last_score = my.last_score AND quiz_result.updated_at > my.updated_at)
               ) AS rank''',
            (user_id,)
        ) as c:
            row = await c.fetchone()
            return row[0] if row else None

# ============================ БД: история попыток и лимиты ============================
async def insert_attempt(user_id: int, display_name: str, score: int, total: int):
    finished_at = utc_now_iso()
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            '''INSERT INTO quiz_attempt (user_id, display_name, score, total, finished_at)
               VALUES (?, ?, ?, ?, ?)''',
            (user_id, display_name, score, total, finished_at)
        )
        await db.commit()

async def attempts_count_today(user_id: int) -> int:
    today_utc = datetime.now(timezone.utc).date()
    start = datetime(today_utc.year, today_utc.month, today_utc.day, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    end = (datetime(today_utc.year, today_utc.month, today_utc.day, tzinfo=timezone.utc) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            '''SELECT COUNT(*) FROM quiz_attempt
               WHERE user_id = ? AND finished_at >= ? AND finished_at < ?''',
            (user_id, start, end)
        ) as c:
            row = await c.fetchone()
            return int(row[0]) if row else 0

async def get_attempts_by_user(user_id: int, limit: int = 10):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            '''SELECT score, total, finished_at
               FROM quiz_attempt
               WHERE user_id = ?
               ORDER BY finished_at DESC
               LIMIT ?''',
            (user_id, limit)
        ) as c:
            return await c.fetchall()

async def get_user_best_in_range(user_id: int, start_iso: str, end_iso: str):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            '''SELECT MAX(score), MAX(total) FROM quiz_attempt
               WHERE user_id = ? AND finished_at >= ? AND finished_at < ?''',
            (user_id, start_iso, end_iso)
        ) as c:
            row = await c.fetchone()
            if row and row[0] is not None:
                return int(row[0]), int(row[1])
            return None

async def get_monthly_best_leaderboard(start_iso: str, end_iso: str, limit: int = 10):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            '''SELECT qa.user_id,
                      MAX(qa.score) AS best_score,
                      MAX(qa.total) AS total
               FROM quiz_attempt qa
               WHERE qa.finished_at >= ? AND qa.finished_at < ?
               GROUP BY qa.user_id
               ORDER BY best_score DESC''',
            (start_iso, end_iso)
        ) as c:
            best_rows = await c.fetchall()
    result = []
    for user_id, best_score, total in best_rows:
        async with aiosqlite.connect(DB_NAME) as db2:
            async with db2.execute('SELECT display_name FROM quiz_result WHERE user_id = ?', (user_id,)) as c2:
                row = await c2.fetchone()
                name = row[0] if row else None
        result.append((user_id, name, int(best_score or 0), int(total or TOTAL_Q)))
    return result[:limit]

async def get_monthly_rank(user_id: int, start_iso: str, end_iso: str) -> Optional[int]:
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            '''SELECT MAX(score) FROM quiz_attempt
               WHERE user_id = ? AND finished_at >= ? AND finished_at < ?''',
            (user_id, start_iso, end_iso)
        ) as c:
            row = await c.fetchone()
            if not row or row[0] is None:
                return None
            my_best = int(row[0])
        async with db.execute(
            '''SELECT COUNT(*) FROM (
                   SELECT user_id, MAX(score) AS best
                   FROM quiz_attempt
                   WHERE finished_at >= ? AND finished_at < ?
                   GROUP BY user_id
               ) t
               WHERE t.best > ?''',
            (start_iso, end_iso, my_best)
        ) as c2:
            row2 = await c2.fetchone()
            higher = int(row2[0]) if row2 else 0
            return higher + 1

# ============================ ЭКСПОРТ В CSV ============================
async def export_user_attempts_csv(user_id: int, path: str):
    import csv
    rows = await get_attempts_by_user(user_id, limit=10_000)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["score", "total", "finished_at"])
        for score, total, finished_at in rows:
            w.writerow([score, total, finished_at])

async def export_all_attempts_csv(path: str):
    import csv
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            '''SELECT user_id, display_name, score, total, finished_at
               FROM quiz_attempt
               ORDER BY finished_at DESC'''
        ) as c:
            rows = await c.fetchall()
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["user_id", "display_name", "score", "total", "finished_at"])
        for user_id, name, score, total, finished_at in rows:
            w.writerow([user_id, name or "", score, total, finished_at])

async def count_users() -> int:
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            'SELECT COUNT(DISTINCT user_id) FROM (SELECT user_id FROM quiz_result UNION SELECT user_id FROM quiz_attempt)'
        ) as c:
            row = await c.fetchone()
            return int(row[0]) if row else 0

async def get_all_known_user_ids() -> list[int]:
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            'SELECT DISTINCT user_id FROM (SELECT user_id FROM quiz_result UNION SELECT user_id FROM quiz_attempt)'
        ) as c:
            return [int(r[0]) for r in await c.fetchall()]

# ============================ ЛИМИТ (quiz_config) ============================
async def get_current_limit() -> int:
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            '''CREATE TABLE IF NOT EXISTS quiz_config (
                   key TEXT PRIMARY KEY,
                   value TEXT NOT NULL
               )'''
        )
        await db.commit()
        async with db.execute("SELECT value FROM quiz_config WHERE key='max_attempts_per_day'") as c:
            row = await c.fetchone()
            if row:
                try:
                    return max(1, min(MAX_LIMIT_HARD, int(row[0])))
                except Exception:
                    pass
        await db.execute(
            "INSERT OR REPLACE INTO quiz_config (key, value) VALUES ('max_attempts_per_day', ?)",
            (str(ENV_DEFAULT_LIMIT),)
        )
        await db.commit()
        return ENV_DEFAULT_LIMIT

async def set_current_limit(new_limit: int):
    new_limit = max(1, min(MAX_LIMIT_HARD, new_limit))
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO quiz_config (key, value) VALUES ('max_attempts_per_day', ?)",
            (str(new_limit),)
        )
        await db.commit()

# ============================ РЕМЕДИАЛЬНЫЕ ССЫЛКИ ============================
async def send_remedial_links(message: types.Message, user_id: int, max_items: int = 10):
    wrong = await get_wrong_list(user_id)
    if not wrong:
        await message.answer("Отлично! У вас не было ошибок — так держать 💪")
        return

    items = []
    seen = set()
    for q_idx in wrong:
        if 0 <= q_idx < len(quiz_data):
            for res in quiz_data[q_idx].get('resources', []):
                # ключ для дедупликации
                key = (res.get('title'), res.get('url'))
                if key in seen:
                    continue
                seen.add(key)
                items.append(res)

    if not items:
        await message.answer("Есть ошибки, но пока нет материалов для этих тем. Скоро добавим 🛠️")
        return

    head = "Материалы по темам, где были ошибки:\n\n"
    char_limit = 3500  # запас под лимит 4096
    text = head

    for i, res in enumerate(items[:max_items], start=1):
        # ЭКРАНИРУЕМ только текст, не URL
        title = html.escape(str(res.get('title', 'Без названия')), quote=False)
        summary = html.escape(str(res.get('summary', '')), quote=False)
        url = res.get('url', '').strip()

        line = f"{i}. <b>{title}</b>\n{summary}\n{url}\n\n"

        if len(text) + len(line) > char_limit:
            await message.answer(text)
            text = ""
        text += line

    if text:
        await message.answer(text)


# ============================ ИНИЦИАЛИЗАЦИЯ БД ============================
async def create_table():
    async with aiosqlite.connect(DB_NAME) as db:
        # quiz_state: добавили wrong_json для хранения индексов неправильных вопросов
        await db.execute(
            '''CREATE TABLE IF NOT EXISTS quiz_state (
                   user_id INTEGER PRIMARY KEY,
                   question_index INTEGER,
                   score INTEGER DEFAULT 0,
                   wrong_json TEXT DEFAULT "[]"
               )'''
        )
        # миграции для старых БД
        try:
            await db.execute('ALTER TABLE quiz_state ADD COLUMN score INTEGER DEFAULT 0')
        except Exception:
            pass
        try:
            await db.execute('ALTER TABLE quiz_state ADD COLUMN wrong_json TEXT DEFAULT "[]"')
        except Exception:
            pass

        # последние результаты
        await db.execute(
            '''CREATE TABLE IF NOT EXISTS quiz_result (
                   user_id INTEGER PRIMARY KEY,
                   display_name TEXT,
                   last_score INTEGER NOT NULL,
                   total INTEGER NOT NULL,
                   updated_at TEXT NOT NULL
               )'''
        )

        # история попыток
        await db.execute(
            '''CREATE TABLE IF NOT EXISTS quiz_attempt (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   user_id INTEGER NOT NULL,
                   display_name TEXT,
                   score INTEGER NOT NULL,
                   total INTEGER NOT NULL,
                   finished_at TEXT NOT NULL
               )'''
        )

        # конфиг
        await db.execute(
            '''CREATE TABLE IF NOT EXISTS quiz_config (
                   key TEXT PRIMARY KEY,
                   value TEXT NOT NULL
               )'''
        )
        # инициализируем лимит, если его нет
        await db.execute(
            "INSERT OR IGNORE INTO quiz_config (key, value) VALUES ('max_attempts_per_day', ?)",
            (str(ENV_DEFAULT_LIMIT),)
        )
        await db.commit()

# ============================ ТОЧКА ВХОДА ============================
async def main():
    # await bot.delete_webhook(drop_pending_updates=True)
    await create_table()
    _ = await get_current_limit()  # прогреть конфиг
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
