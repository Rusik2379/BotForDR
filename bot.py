import asyncio
import aiosqlite

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo


BOT_TOKEN = ""  # обязательно новый токен
DB_PATH = "birthdays.db"
BARNAUL_TZ = ZoneInfo("Asia/Barnaul")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

waiting_for_birthday_input = set()


# ----------------- Вспомогательное -----------------

def is_valid_date(date_text: str) -> bool:
    try:
        datetime.strptime(date_text, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def calc_next_birthday_for_year(birth_date_str: str, year: int) -> date:
    """
    birth_date_str в формате YYYY-MM-DD.
    Возвращает дату ДР в указанном году.
    Для 29 февраля в невисокосный год -> 28 февраля.
    """
    dt = datetime.strptime(birth_date_str, "%Y-%m-%d").date()
    month, day = dt.month, dt.day

    try:
        return date(year, month, day)
    except ValueError:
        # случай 29.02 в невисокосный год
        return date(year, 2, 28)


def days_until_birthday(birth_date_str: str, today_local: date) -> int:
    """
    Считает, сколько дней до ближайшего ДР от today_local.
    """
    this_year_bd = calc_next_birthday_for_year(birth_date_str, today_local.year)

    if this_year_bd >= today_local:
        next_bd = this_year_bd
    else:
        next_bd = calc_next_birthday_for_year(birth_date_str, today_local.year + 1)

    return (next_bd - today_local).days


# ----------------- База данных -----------------

async def init_db(db_path: str = DB_PATH) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON;")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_user_id INTEGER NOT NULL UNIQUE,
                username TEXT,
                first_name TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS birthdays (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                friend_name TEXT NOT NULL,
                birth_date TEXT NOT NULL, -- YYYY-MM-DD
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
        """)

        # Таблица для защиты от дублей напоминаний
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sent_reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                birthday_id INTEGER NOT NULL,
                remind_type TEXT NOT NULL,        -- WEEK, DAY, TODAY
                remind_date TEXT NOT NULL,        -- YYYY-MM-DD (локальная дата Барнаула)
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, birthday_id, remind_type, remind_date),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (birthday_id) REFERENCES birthdays(id) ON DELETE CASCADE
            );
        """)

        await db.commit()


async def add_or_update_user(
    tg_user_id: int,
    username: str | None,
    first_name: str | None,
    db_path: str = DB_PATH
) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            INSERT INTO users (tg_user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(tg_user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name;
        """, (tg_user_id, username, first_name))
        await db.commit()


async def add_birthday_to_db(
    tg_user_id: int,
    friend_name: str,
    birth_date: str,
    db_path: str = DB_PATH
) -> bool:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON;")

        cursor = await db.execute(
            "SELECT id FROM users WHERE tg_user_id = ?;",
            (tg_user_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return False

        user_id = row[0]

        await db.execute("""
            INSERT INTO birthdays (user_id, friend_name, birth_date)
            VALUES (?, ?, ?);
        """, (user_id, friend_name, birth_date))
        await db.commit()

    return True


async def get_user_birthdays(tg_user_id: int, db_path: str = DB_PATH) -> list[tuple[str, str]]:
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute("""
            SELECT b.friend_name, b.birth_date
            FROM birthdays b
            JOIN users u ON u.id = b.user_id
            WHERE u.tg_user_id = ?
            ORDER BY b.birth_date;
        """, (tg_user_id,))
        rows = await cursor.fetchall()
        return rows


# ----------------- Напоминания -----------------

async def reminder_already_sent(
    db: aiosqlite.Connection,
    user_id: int,
    birthday_id: int,
    remind_type: str,
    remind_date: str
) -> bool:
    cursor = await db.execute("""
        SELECT 1
        FROM sent_reminders
        WHERE user_id = ? AND birthday_id = ? AND remind_type = ? AND remind_date = ?
        LIMIT 1;
    """, (user_id, birthday_id, remind_type, remind_date))
    row = await cursor.fetchone()
    return row is not None


async def mark_reminder_sent(
    db: aiosqlite.Connection,
    user_id: int,
    birthday_id: int,
    remind_type: str,
    remind_date: str
) -> None:
    await db.execute("""
        INSERT OR IGNORE INTO sent_reminders (user_id, birthday_id, remind_type, remind_date)
        VALUES (?, ?, ?, ?);
    """, (user_id, birthday_id, remind_type, remind_date))


async def birthday_reminder_worker():
    """
    Фоновый воркер:
    - работает по времени Барнаула
    - проверяет ДР и шлёт напоминания за 7 дней, за 1 день и в день ДР
    """
    while True:
        try:
            now_local = datetime.now(BARNAUL_TZ)
            today_local = now_local.date()
            today_str = today_local.isoformat()

            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("PRAGMA foreign_keys = ON;")

                # Берём все записи ДР с владельцами
                cursor = await db.execute("""
                    SELECT
                        b.id,           -- birthday_id
                        b.friend_name,
                        b.birth_date,
                        u.id,           -- internal user_id
                        u.tg_user_id
                    FROM birthdays b
                    JOIN users u ON u.id = b.user_id;
                """)
                rows = await cursor.fetchall()

                for birthday_id, friend_name, birth_date, user_id, tg_user_id in rows:
                    delta = days_until_birthday(birth_date, today_local)

                    remind_type = None
                    if delta == 7:
                        remind_type = "WEEK"
                        text = f"⏰ Через неделю день рождения у {friend_name} ({birth_date})."
                    elif delta == 1:
                        remind_type = "DAY"
                        text = f"🔔 Завтра день рождения у {friend_name} ({birth_date})."
                    elif delta == 0:
                        remind_type = "TODAY"
                        text = f"🎉 Сегодня день рождения у {friend_name}! Поздравь его/её 🎂"
                    else:
                        continue

                    already = await reminder_already_sent(
                        db=db,
                        user_id=user_id,
                        birthday_id=birthday_id,
                        remind_type=remind_type,
                        remind_date=today_str
                    )
                    if already:
                        continue

                    # Отправляем сообщение пользователю
                    try:
                        await bot.send_message(chat_id=tg_user_id, text=text)
                        await mark_reminder_sent(
                            db=db,
                            user_id=user_id,
                            birthday_id=birthday_id,
                            remind_type=remind_type,
                            remind_date=today_str
                        )
                    except Exception as send_err:
                        print(f"[WARN] Не удалось отправить сообщение user={tg_user_id}: {send_err}")

                await db.commit()

        except Exception as e:
            print(f"[ERROR] reminder worker: {e}")

        # Проверяем раз в час (достаточно для ежедневных напоминаний)
        await asyncio.sleep(3600)


# -------------------- Хэндлеры --------------------

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user = message.from_user
    if user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    await add_or_update_user(
        tg_user_id=user.id,
        username=user.username,
        first_name=user.first_name
    )

    kb = [
        [
            types.KeyboardButton(text="Показать все дни рождения"),
            types.KeyboardButton(text="Добавить день рождения")
        ],
    ]
    keyboard = types.ReplyKeyboardMarkup(
        keyboard=kb,
        resize_keyboard=True,
        input_field_placeholder="Выберите действие"
    )

    await message.answer(
        "Привет! Я бот для дней рождения.\n"
        "Работаю по времени Барнаула (Asia/Barnaul).",
        reply_markup=keyboard
    )


@dp.message(F.text == "Показать все дни рождения")
async def show_birthdays(message: types.Message):
    user = message.from_user
    if user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    birthdays = await get_user_birthdays(user.id)

    if not birthdays:
        await message.answer("У тебя пока нет добавленных дней рождения.")
        return

    text_lines = ["Твои дни рождения:"]
    for i, (friend_name, birth_date) in enumerate(birthdays, start=1):
        text_lines.append(f"{i}. {friend_name} — {birth_date}")

    await message.answer("\n".join(text_lines))


@dp.message(F.text == "Добавить день рождения")
async def add_birthday_start(message: types.Message):
    user = message.from_user
    if user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    waiting_for_birthday_input.add(user.id)

    await message.answer(
        "Введи данные в формате:\n"
        "Имя YYYY-MM-DD\n\n"
        "Пример: Иван 2000-05-17\n"
        "Для отмены напиши: Отмена"
    )


@dp.message()
async def process_birthday_input_or_echo(message: types.Message):
    user = message.from_user
    if user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    tg_user_id = user.id
    text = (message.text or "").strip()

    # Не в режиме ввода -> fallback
    if tg_user_id not in waiting_for_birthday_input:
        await message.answer(f"Я получил твоё сообщение: {message.text}")
        return

    # Режим добавления ДР
    if text.lower() == "отмена":
        waiting_for_birthday_input.discard(tg_user_id)
        await message.answer("Добавление отменено.")
        return

    parts = text.rsplit(" ", 1)
    if len(parts) != 2:
        await message.answer(
            "Неверный формат.\n"
            "Нужно: Имя YYYY-MM-DD\n"
            "Пример: Иван 2000-05-17"
        )
        return

    friend_name = parts[0].strip()
    birth_date = parts[1].strip()

    if not friend_name:
        await message.answer("Имя не должно быть пустым.")
        return

    if not is_valid_date(birth_date):
        await message.answer(
            "Дата некорректна.\n"
            "Используй формат YYYY-MM-DD, например 2000-05-17"
        )
        return

    ok = await add_birthday_to_db(tg_user_id, friend_name, birth_date)
    if ok:
        waiting_for_birthday_input.discard(tg_user_id)
        await message.answer(f"✅ Добавил: {friend_name} — {birth_date}")
    else:
        await message.answer("❌ Не удалось добавить. Сначала нажми /start.")


# -------------------- Запуск --------------------

async def main():
    await init_db()

    # Запускаем фоновый воркер напоминаний
    asyncio.create_task(birthday_reminder_worker())

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
