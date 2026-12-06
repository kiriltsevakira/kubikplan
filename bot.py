import asyncio, io, json, logging, os, traceback
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import fitz, docx
from aiohttp import ClientSession
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
                           InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from gigachat import GigaChat

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)s | %(message)s")
for noisy in ("httpx", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("kubikplan")

# ==== Ключи приходят из переменных окружения
TOKEN = os.environ.get("BOT_TOKEN", "")
GIGA_KEY = os.environ.get("GIGA_KEY", "")

DATA_FILE = "plans.json"
MAX_STAGES = 12

# Часовой пояс пользователя — московский. Сервер живёт в UTC,
# поэтому все «сейчас», дедлайны и напоминания считаем по Москве.
MOSCOW = ZoneInfo("Europe/Moscow")

# Папка, где лежит сам bot.py — картинки welcome.png и plan_ready.png
# ищутся рядом с ним, независимо от того, откуда запущен скрипт
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


class WindowsProxySession(AiohttpSession):
    async def create_session(self):
        if self._session is None or self._session.closed:
            self._session = ClientSession(trust_env=True)
        return self._session


bot = Bot(TOKEN, session=WindowsProxySession(),
          default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
giga = GigaChat(credentials=GIGA_KEY, scope="GIGACHAT_API_PERS",
                model="GigaChat-2-Max", verify_ssl_certs=False)


class Steps(StatesGroup):
    subject = State()
    course = State()
    task = State()        # задание: файл или текст
    deadline = State()    # дедлайн — ОТДЕЛЬНЫМ сообщением
    build = State()       # пошаговая сборка: этапы по одному (кнопки)
    dates = State()       # срок каждого этапа отдельно (кнопки)
    remind = State()      # напоминания: 1 или 2 раза в день


# ---------- хранилище ----------
def load_plans():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_plans(p):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False, indent=2)


def extract_text_from_bytes(name, data: bytes) -> str:
    """Читает задание прямо из памяти — файлы НИКУДА на диск не сохраняются."""
    n = (name or "").lower()
    if n.endswith(".pdf"):
        return "\n".join(page.get_text()
                         for page in fitz.open(stream=data, filetype="pdf"))
    if n.endswith(".docx"):
        return "\n".join(par.text for par in docx.Document(io.BytesIO(data)).paragraphs)
    return data.decode("utf-8", errors="ignore")


def parse_date(s):
    try:
        return datetime.strptime(s, "%d.%m.%Y").date()
    except (ValueError, TypeError):
        return None


def parse_when(text, today):
    """Понимает дату ДД.ММ.ГГГГ, «через N дней», «завтра», «послезавтра»."""
    t = (text or "").lower()
    idx = t.find("через")
    if idx != -1:
        num = ""
        for ch in t[idx + 5:]:
            if ch.isdigit():
                num += ch
            elif num:
                break
        if num.isdigit():
            return today + timedelta(days=int(num))
    if "послезавтра" in t:
        return today + timedelta(days=2)
    if "завтра" in t:
        return today + timedelta(days=1)
    for word in (text or "").replace(",", " ").split():
        parts = word.strip(".,;:!?()").split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            try:
                return datetime.strptime(".".join(parts), "%d.%m.%Y").date()
            except ValueError:
                pass
    return None


def parse_times(text):
    """Разбирает ПОЛНЫЕ времена ЧЧ:ММ в порядке ввода. Одно или два времени."""
    out = []
    for word in (text or "").replace(",", " ").split():
        if ":" in word:
            parts = word.split(":")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                h, mnt = int(parts[0]), int(parts[1])
                if 0 <= h <= 23 and 0 <= mnt <= 59:
                    t = f"{h:02d}:{mnt:02d}"
                    if t not in out:
                        out.append(t)
    return out[:2]


# ==== нейросеть ====
def strip_fences(text):
    """Убирает markdown-заборчики из ответа модели (без регулярных выражений)."""
    text = (text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) > 1 and lines[0].startswith("```"):
            text = "\n".join(lines[1:])
        text = text.rstrip()
        if text.endswith("```"):
            text = text[:-3]
    return text.strip()


async def ask_giga(prompt):
    try:
        resp = await asyncio.to_thread(giga.chat, prompt)
        content = resp.choices[0].message.content or ""
        log.info("GigaChat ответил (%d символов)", len(content))
        return content
    except Exception:
        log.error("GigaChat недоступен:\n%s", traceback.format_exc())
        return None


def extract_json_array(raw):
    """Достаёт JSON-массив из ответа модели без регулярных выражений."""
    if not raw:
        return []
    text = strip_fences(raw)
    i, j = text.find("["), text.rfind("]")
    if i == -1 or j <= i:
        return []
    try:
        return json.loads(text[i:j + 1])
    except Exception:
        log.warning("Не разобрали JSON из ответа модели: %s", (raw or "")[:200])
        return []


def parse_titles(raw):
    out = []
    for item in extract_json_array(raw):
        if isinstance(item, str) and item.strip():
            out.append({"title": item.strip()[:120]})
        elif isinstance(item, dict):
            t = item.get("title") or item.get("name")
            if t:
                out.append({"title": str(t).strip()[:120],
                            "desc": str(item.get("desc", "")).strip()})
    return out[:MAX_STAGES]


ACCEPT_WORDS = {"ок", "окей", "да", "давай", "хорошо", "принято", "согласна",
                "согласен", "норм", "верно", "ага", "угу", "принимаю",
                "нормально", "нравится", "го"}

SYSTEM_BUILD = (
    "Ты — КубикПлан, методист в стиле LEGO для студентов. Ты УЖЕ проанализировал задание "
    "студента и знаешь, из каких этапов состоит работа над ним. Сейчас вы собираете план "
    "ПО ОДНОМУ этапу за ход. Предложи ровно ОДИН следующий этап: короткое название и 1-2 "
    "предложения, что конкретно в него входит и почему он нужен именно в этом задании. "
    "Заверши вопросом: согласен или предложит свой вариант. НЕ выдавай несколько этапов "
    "сразу. Если все нужные этапы уже приняты — выведи ровно одну строку «ПЛАН_ГОТОВ». "
    "Отвечай по-русски, дружелюбно, на «ты», без JSON и без markdown.")


def plan_base(task, subject, deadline):
    return f"Задание студента: {task[:2500]}\nПредмет: {subject}\nДедлайн: {deadline}\n"


def build_step_prompt(task, subject, deadline, accepted, user_variant=None):
    lines = [f"Задание студента: {task[:2500]}", f"Предмет: {subject}",
             f"Дедлайн: {deadline}", "Уже принятые этапы плана:"]
    if accepted:
        lines += [f"{i + 1}. {s['title']}" for i, s in enumerate(accepted)]
    else:
        lines.append("(пока ни одного)")
    if user_variant:
        lines.append(f"Студент только что предложил свой вариант: «{user_variant}». Он уже "
                     f"добавлен в план. Кратко оцени его (1-2 предложения: что хорошо, что "
                     f"уточнить) и предложи следующий этап.")
    else:
        lines.append("Предложи СЛЕДУЮЩИЙ этап.")
    return SYSTEM_BUILD + "\n\n" + "\n".join(lines)


# ---------- клавиатуры ----------
def course_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=f"{i} курс") for i in (1, 2, 3, 4)]],
        resize_keyboard=True)


def build_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Окей, дальше", callback_data="kp:accept"),
         InlineKeyboardButton(text="✍️ Изменить шаг", callback_data="kp:own")],
    ])


def date_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Согласиться", callback_data="kp:date_ok"),
         InlineKeyboardButton(text="✍️ Изменить срок", callback_data="kp:date_change")],
        [InlineKeyboardButton(text="🤖 Распределить автоматически", callback_data="kp:auto")],
    ])


def remind_count_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔔 Один раз в день", callback_data="kp:once")],
        [InlineKeyboardButton(text="🔔🔔 Два раза в день", callback_data="kp:twice")],
    ])


def first_line(text):
    line = (text or "").splitlines()[0].strip(" •-–—*")
    return line[:120] if line else (text or "")[:120]


def propose_one_date(stages, idx, deadline_str, today):
    """Предлагает срок для этапа idx: не раньше завтра и не раньше, чем
    следующий день после последнего принятого срока; последний этап — за день до дедлайна."""
    ddl = parse_date(deadline_str)
    if ddl is None or ddl <= today:
        return None
    remaining = len(stages) - idx
    if remaining <= 0:
        return None
    prev = None
    for s in stages[:idx]:
        d = parse_date(s.get("date"))
        if d and (prev is None or d > prev):
            prev = d
    start = today + timedelta(days=1)
    if prev and prev + timedelta(days=1) > start:
        start = prev + timedelta(days=1)
    last = max(start, ddl - timedelta(days=1))
    span = (last - start).days
    if remaining == 1:
        return last
    return start + timedelta(days=int(round(span / (remaining - 1))))


def auto_dates(stages, idx, deadline_str, today):
    """Распределяет ВСЕ оставшиеся этапы: первый — завтра, последний — за день до дедлайна."""
    ddl = parse_date(deadline_str)
    if ddl is None or ddl <= today:
        return None
    remaining = len(stages) - idx
    if remaining <= 0:
        return None
    prev = None
    for s in stages[:idx]:
        d = parse_date(s.get("date"))
        if d and (prev is None or d > prev):
            prev = d
    start = today + timedelta(days=1)
    if prev and prev + timedelta(days=1) > start:
        start = prev + timedelta(days=1)
    last = max(start, ddl - timedelta(days=1))
    span = (last - start).days
    if remaining == 1:
        return [last]
    return [start + timedelta(days=int(round(k * span / (remaining - 1))))
            for k in range(remaining)]


async def send_image(chat_id: int, filename: str, caption: str):
    path = os.path.join(BASE_DIR, filename)
    try:
        await bot.send_photo(chat_id, photo=FSInputFile(path), caption=caption)
    except Exception as e:
        log.warning("Картинка %s не отправилась (%s) — шлю текстом", filename, type(e).__name__)
        await bot.send_message(chat_id, caption)


def plan_lines(d, with_dates=True):
    lines = [f"🎓 {d['subject']} ({d['course']}), дедлайн {d['deadline']}:"]
    for i, s in enumerate(d["stages"]):
        if with_dates and s.get("date"):
            lines.append(f"🟦 Кубик {i + 1}: {s['title']} — до {s['date']}")
        else:
            lines.append(f"🟦 Кубик {i + 1}: {s['title']}")
    return lines


def times_text(times):
    if not times:
        return "не заданы"
    if len(times) == 1:
        return times[0]
    return f"{times[0]} и {times[1]}"


# ============================================================
# КОМАНДЫ
# ============================================================
@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await send_image(m.chat.id, "welcome.png",
        "Привет, строитель! 🧱\nЯ — <b>КубикПлан</b>.\n"
        "Я не планирую за тебя — помогаю собрать план самому, как конструктор: "
        "подскажу, чего не хватает, и напомню о каждом кубике.\n\nГотов? Погнали — /plan")


@dp.message(Command("help"))
async def help_cmd(m: Message):
    await m.answer("🧱 <b>Инструкция по сборке</b>\n"
                   "/plan — собрать новый план\n"
                   "/myplans — мои башни и их кубики\n"
                   "/remind 09:00 — напоминать 1 раз в день\n"
                   "/remind 09:00 20:00 — напоминать 2 раза в день\n"
                   "/test — проверить напоминание прямо сейчас\n"
                   "/cancel — прервать сборку\n\n"
                   "Порядок: предмет → курс → задание → дедлайн → этапы по одному кубику "
                   "(✅ Окей, дальше / ✍️ Изменить шаг) → сроки каждого этапа "
                   "(✅ Согласиться / ✍️ Изменить срок / 🤖 Распределить автоматически) → "
                   "напоминания (1 или 2 раза в день).")


@dp.message(Command("cancel"))
async def cancel_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Сборка прервана. Набери /plan, когда будешь готов 🧱")


@dp.message(Command("plan"))
async def plan_cmd(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Steps.subject)
    await m.answer("Шаг 1 из 6 🔩 <b>Какой предмет?</b>\nНапример: «Операционные системы».")


@dp.message(Command("remind"))
async def set_remind(m: Message):
    times = parse_times(m.text)
    if not times:
        return await m.answer("Формат: /remind 09:00 — 1 раз в день, или "
                              "/remind 09:00 20:00 — 2 раза в день 🔔")
    plans = load_plans()
    p = plans.get(str(m.chat.id))
    if not p:
        return await m.answer("Сначала собери план через /plan 🧱")
    p["remind_times"] = times
    p["last_remind"] = ""
    save_plans(plans)
    await m.answer(f"Готово! Теперь напоминаю в {times_text(times)} 🔔 Проверить сейчас: /test")


@dp.message(Command("test"))
async def test_remind(m: Message):
    p = load_plans().get(str(m.chat.id))
    if not p:
        return await m.answer("Сначала собери план через /plan 🧱")
    await bot.send_message(m.chat.id,
        f"🔔 <b>Тест напоминания</b> ({p['subject']}):\n{overview(p, datetime.now(MOSCOW).date())}\n\n"
        f"Если сообщение дошло — доставка работает. Настоящие придут в "
        f"{times_text(p.get('remind_times', []))}. Если время сегодня уже прошло — "
        f"первое напоминание придёт завтра.")


@dp.message(Command("myplans"))
async def myplans(m: Message):
    p = load_plans().get(str(m.chat.id))
    if not p:
        return await m.answer("Пока башен нет 🧱 Набери /plan, чтобы собрать первую!")
    lines = [f"🎓 {p['subject']} ({p['course']}), дедлайн {p['deadline']}, "
             f"напоминания: {times_text(p.get('remind_times', []))}:"]
    for i, s in enumerate(p["stages"]):
        lines.append(f"  🟦 {s['title']} — до {s['date']}")
    await m.answer("\n".join(lines))


# ============================================================
# СЦЕНАРИЙ
# ============================================================
@dp.message(Steps.subject)
async def ask_course(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Напиши предмет текстом 🔩")
    await state.update_data(subject=m.text)
    await state.set_state(Steps.course)
    await m.answer("Шаг 2 из 6 🎓 <b>На каком ты курсе?</b>", reply_markup=course_kb())


@dp.message(Steps.course)
async def ask_task(m: Message, state: FSMContext):
    await state.update_data(course=m.text)
    await state.set_state(Steps.task)
    await m.answer("Шаг 3 из 6 📎 <b>Пришли ЗАДАНИЕ.</b>\n"
                   "Файлом (PDF, Word) или текстом. Дедлайн пришлём следующим сообщением — "
                   "тут пока не надо!")


@dp.message(Steps.task)
async def got_task(m: Message, state: FSMContext):
    if m.photo:
        return await m.answer("Фото принял! Но я читаю только текст — пришли задание "
                              "файлом PDF/Word или текстом 🙂")
    if m.document:
        f = await bot.get_file(m.document.file_id)
        data = await bot.download_file(f.file_path)
        raw = data.read() if hasattr(data, "read") else data
        try:
            task = extract_text_from_bytes(m.document.file_name, raw)[:3000]
        except Exception:
            task = ""
        if not task:
            return await m.answer("Файл не смог прочитать 🤔 Пришли PDF/Word или текст задания.")
    else:
        task = (m.text or "").strip()
        if not task:
            return await m.answer("Пришли задание файлом PDF/Word или текстом 🙂")
    await state.update_data(task=task)
    await state.set_state(Steps.deadline)
    await m.answer("📎 Задание принял! А теперь <b>Шаг 4 — дедлайн.</b>\n"
                   "Напиши его отдельным сообщением: ДД.ММ.ГГГГ (например, 20.12.2026), "
                   "или «через 5 дней», или «завтра».\n\n⚠️ Дата должна быть <b>в будущем</b> — "
                   "прошедшие числа и сегодня не принимаются.")


@dp.message(Steps.deadline)
async def got_deadline(m: Message, state: FSMContext):
    when = parse_when(m.text, datetime.now(MOSCOW).date())
    if when is None:
        return await m.answer("Не понял дату 🤔 Формат: ДД.ММ.ГГГГ (например 20.12.2026), "
                              "«через 5 дней» или «завтра»")
    today = datetime.now(MOSCOW).date()
    if when <= today:
        return await m.answer("🚫 Эта дата уже прошла или наступила сегодня. "
                              "Дедлайн должен быть <b>в будущем</b> — не раньше завтра.\n"
                              "Напиши новую дату: ДД.ММ.ГГГГ, «через N дней» или «завтра» 🙂")
    await state.update_data(deadline=when.strftime("%d.%m.%Y"))
    await state.update_data(stages=[], proposal=None, awaiting_own=False)
    await state.set_state(Steps.build)
    await m.answer(f"🗓 Дедлайн: <b>{when.strftime('%d.%m.%Y')}</b>.\n\n"
                   "Теперь собираем план <b>вместе</b> 🧠 — методист изучил твоё задание и "
                   "предлагает этапы по одному кубику. Ты решаешь: взять этап или предложить "
                   "свой — так план остаётся твоим.")
    d = await state.get_data()
    await propose_next_stage(m.chat.id, state, d)


# ---------- сборка: этапы по одному, только кнопки ----------
async def propose_next_stage(chat_id: int, state: FSMContext, d, user_variant=None):
    accepted = d.get("stages", [])
    if len(accepted) >= MAX_STAGES:
        return await finish_build(chat_id, state, d)
    raw = await ask_giga(build_step_prompt(d["task"], d["subject"], d["deadline"],
                                           accepted, user_variant))
    if raw is None:
        await state.update_data(giga_down=True)
        return await bot.send_message(chat_id,
            "⚠️ Методист временно недоступен. Пиши этапы сам — по одному сообщению, "
            "я буду принимать. Когда напишешь все — напиши <code>собрано</code>, "
            "и перейдём к срокам.")
    await state.update_data(giga_down=False, awaiting_own=False)
    if "ПЛАН_ГОТОВ" in raw:
        if accepted:
            return await finish_build(chat_id, state, d)
        return await bot.send_message(chat_id,
            "Методист считает, что стартовать стоит с тебя: напиши свой первый этап 🧱\n"
            "(или нажми ✍️ Изменить шаг и введи его)")
    await state.update_data(proposal=raw.strip()[:600])
    await bot.send_message(chat_id,
        f"🧱 {raw.strip()[:600]}\n\n"
        "👇 <b>Выбери кнопкой:</b>\n"
        "• ✅ <b>Окей, дальше</b> — берём этот этап и идём к следующему\n"
        "• ✍️ <b>Изменить шаг</b> — напишешь этот кубик сам",
        reply_markup=build_kb())


@dp.callback_query(Steps.build, F.data == "kp:accept")
async def cb_accept(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    d = await state.get_data()
    if not d.get("proposal"):
        return await cq.message.answer("Сначала дождись предложения методиста 🧱")
    accepted_title = first_line(d["proposal"])
    d["stages"].append({"title": accepted_title})
    await state.update_data(stages=d["stages"])
    await cq.message.answer(f"✅ Принято: «{accepted_title}»")
    await propose_next_stage(cq.message.chat.id, state, await state.get_data())


@dp.callback_query(Steps.build, F.data == "kp:own")
async def cb_own(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await state.update_data(awaiting_own=True)
    await cq.message.answer("Окей! ✍️ Напиши название своего этапа одним сообщением — "
                            "запишу его в план вместо предложенного.")


@dp.message(Steps.build)
async def build_step(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Напиши текстом или выбери кнопку под сообщением методиста 🧱")
    d = await state.get_data()
    low = m.text.strip().lower()

    # ждём свой вариант после кнопки ✍️
    if d.get("awaiting_own"):
        user_stage = first_line(m.text)
        d["stages"].append({"title": user_stage})
        await state.update_data(stages=d["stages"], awaiting_own=False)
        await m.answer(f"✅ Записал твой кубик: «{user_stage}»")
        await m.answer("⏳ Методист смотрит твой вариант…")
        return await propose_next_stage(m.chat.id, state, await state.get_data(),
                                        user_variant=user_stage)

    if d.get("giga_down") and low in ("собрано", "готово", "хватит", "закончи"):
        return await finish_build(m.chat.id, state, d)

    if d.get("proposal") and low in ACCEPT_WORDS:
        accepted_title = first_line(d["proposal"])
        d["stages"].append({"title": accepted_title})
        await state.update_data(stages=d["stages"])
        await m.answer(f"✅ Принято: «{accepted_title}»")
        return await propose_next_stage(m.chat.id, state, await state.get_data())

    # любой другой текст — свой вариант этапа, методист оценивает и предлагает следующий
    user_stage = first_line(m.text)
    d["stages"].append({"title": user_stage})
    await state.update_data(stages=d["stages"])
    await m.answer(f"✅ Записал твой кубик: «{user_stage}»")
    await m.answer("⏳ Методист смотрит твой вариант…")
    await propose_next_stage(m.chat.id, state, await state.get_data(), user_variant=user_stage)


# ---------- даты: три кнопки ----------
async def finish_build(chat_id: int, state: FSMContext, d):
    stages = d.get("stages", [])
    if not stages:
        return await bot.send_message(chat_id, "Этапов пока нет 🤔 Предложи хотя бы один сам.")
    await state.set_state(Steps.dates)
    await state.update_data(stage_idx=0, awaiting_date=False)
    await propose_date_for(chat_id, state, 0, stages, d["deadline"], len(stages))


async def propose_date_for(chat_id: int, state: FSMContext, idx: int, stages: list,
                           deadline: str, total: int):
    today = datetime.now(MOSCOW).date()
    proposed = propose_one_date(stages, idx, deadline, today)
    if proposed is None:
        await state.update_data(awaiting_date=True)
        return await bot.send_message(chat_id,
            f"🗓 <b>Этап {idx + 1} из {total}</b>: «{stages[idx]['title']}»\n"
            "Не могу предложить срок автоматически (проверь дедлайн). Напиши свою дату: "
            "ДД.ММ.ГГГГ, «через 3 дня» или «завтра».\n\n"
            "Или нажми 🤖 <b>Распределить автоматически</b> — расставлю все сроки разом.",
            reply_markup=date_kb())
    await state.update_data(proposed_date=proposed.strftime("%d.%m.%Y"), awaiting_date=False)
    await bot.send_message(chat_id,
        f"🗓 <b>Этап {idx + 1} из {total}</b>: «{stages[idx]['title']}»\n"
        f"Дедлайн всей работы: {deadline}.\n"
        f"Предлагаю срок: <b>до {proposed.strftime('%d.%m.%Y')}</b>.\n\n"
        "👇 Подходит?\n"
        "• ✅ <b>Согласиться</b> — ставим этот срок и идём к следующему этапу\n"
        "• ✍️ <b>Изменить срок</b> — напишешь свою дату\n"
        "• 🤖 <b>Распределить автоматически</b> — расставлю все оставшиеся сроки разом",
        reply_markup=date_kb())


async def advance_dates(chat_id: int, state: FSMContext, d):
    stages = d["stages"]
    nxt = d["stage_idx"] + 1
    if nxt < len(stages):
        await state.update_data(stage_idx=nxt)
        return await propose_date_for(chat_id, state, nxt, stages, d["deadline"], len(stages))
    lines = ["🏆 <b>Все кубики с датами!</b>\n"]
    lines += plan_lines(d)
    await bot.send_message(chat_id, "\n".join(lines))
    await go_remind(chat_id, state)


@dp.callback_query(Steps.dates, F.data == "kp:date_ok")
async def cb_date_ok(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    d = await state.get_data()
    proposed = d.get("proposed_date")
    if not proposed:
        return await cq.message.answer("Напиши свою дату: ДД.ММ.ГГГГ, «через 3 дня» или «завтра».")
    i = d["stage_idx"]
    d["stages"][i]["date"] = proposed
    await state.update_data(stages=d["stages"])
    await cq.message.answer(f"✅ Кубик {i + 1}: «{d['stages'][i]['title']}» — до {proposed}")
    await advance_dates(cq.message.chat.id, state, await state.get_data())


@dp.callback_query(Steps.dates, F.data == "kp:date_change")
async def cb_date_change(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await state.update_data(awaiting_date=True)
    await cq.message.answer("Окей! ✍️ Напиши свой срок одним сообщением: "
                            "<code>05.12.2026</code>, <code>через 3 дня</code> или <code>завтра</code>.")


@dp.callback_query(Steps.dates, F.data == "kp:auto")
async def cb_auto_dates(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    d = await state.get_data()
    i = d["stage_idx"]
    today = datetime.now(MOSCOW).date()
    dates = auto_dates(d["stages"], i, d["deadline"], today)
    if dates is None:
        return await cq.message.answer(
            "Не смог распределить автоматически (проверь дедлайн) 🤔 "
            "Напиши даты вручную: ДД.ММ.ГГГГ, «через 3 дня» или «завтра».")
    for k, dte in enumerate(dates):
        d["stages"][i + k]["date"] = dte.strftime("%d.%m.%Y")
    await state.update_data(stages=d["stages"])
    lines = ["🤖 Распределил все оставшиеся сроки:\n"]
    lines += plan_lines(d)
    await cq.message.answer("\n".join(lines))
    await go_remind(cq.message.chat.id, state)


@dp.message(Steps.dates)
async def get_date(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Напиши срок текстом: ДД.ММ.ГГГГ, «через N дней», «завтра» 🗓")
    d = await state.get_data()
    i = d["stage_idx"]
    today = datetime.now(MOSCOW).date()

    when = parse_when(m.text, today)
    if when is None:
        return await m.answer("Не разобрал 🤔 Варианты: <code>05.12.2026</code>, "
                              "<code>через 3 дня</code>, <code>завтра</code>")
    note = ""
    if when < today:
        note = " ⚠️ это уже прошлое число!"
    elif parse_date(d["deadline"]) and when > parse_date(d["deadline"]):
        note = " ⚠️ это позже дедлайна всей работы!"
    d["stages"][i]["date"] = when.strftime("%d.%m.%Y")
    await state.update_data(stages=d["stages"], awaiting_date=False)
    await m.answer(f"✅ Кубик {i + 1}: «{d['stages'][i]['title']}» — до {d['stages'][i]['date']}{note}")
    await advance_dates(m.chat.id, state, await state.get_data())


# ---------- напоминания: 1 или 2 раза в день ----------
async def go_remind(chat_id: int, state: FSMContext):
    await state.set_state(Steps.remind)
    await bot.send_message(chat_id,
        "🔔 Последний шаг: <b>сколько раз в день напоминать?</b>\n\n"
        "• <b>Один раз</b> — одно сообщение с планом на день\n"
        "• <b>Два раза</b> — план на утро и вечерняя сверка «что успел?»\n\n"
        "Выбери кнопкой 👇", reply_markup=remind_count_kb())


@dp.callback_query(Steps.remind, F.data.in_({"kp:once", "kp:twice"}))
async def cb_remind_count(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    if cq.data == "kp:once":
        await state.update_data(remind_count=1)
        await cq.message.answer("🔔 Отлично! Напиши <b>одно время</b> в формате ЧЧ:ММ — "
                                "например <code>20:00</code>.")
    else:
        await state.update_data(remind_count=2)
        await cq.message.answer("🔔🔔 Отлично! Напиши <b>два времени</b> через запятую или "
                                "«и» — например <code>10:30 и 21:45</code>. Утреннее — план "
                                "на день, вечернее — сверка «что успел?»")


@dp.message(Steps.remind)
async def save_plan(m: Message, state: FSMContext):
    times = parse_times(m.text)
    d = await state.get_data()
    need = d.get("remind_count", 2)
    if len(times) != need:
        if need == 1:
            return await m.answer("Нужно <b>одно</b> время в формате ЧЧ:ММ 🤔 "
                                  "Например: <code>20:00</code>")
        return await m.answer("Нужно ровно <b>два</b> времени в формате ЧЧ:ММ 🤔 "
                              "Например: <code>10:30 и 21:45</code>")
    await state.clear()
    plans = load_plans()
    plans[str(m.chat.id)] = {"subject": d["subject"], "course": d["course"],
                             "deadline": d["deadline"], "stages": d["stages"],
                             "remind_times": times, "last_remind": ""}
    save_plans(plans)
    text = ["🏆 <b>Башня собрана — и ты собрал её сам!</b>\n"]
    text += plan_lines(d)
    text.append(f"\n🔔 Напоминаю в {times_text(times)} — это ВЫБРАННОЕ тобой время. "
                "Сменить: /remind ЧЧ:ММ [ЧЧ:ММ]. Проверить доставку сейчас: /test.")
    await send_image(m.chat.id, "plan_ready.png", "\n".join(text))


# ---------- сводка ----------
def overview(p, today):
    lines = []
    ddl = parse_date(p["deadline"])
    if ddl:
        left = (ddl - today).days
        lines.append(f"⏳ До дедлайна {left} дн." if left >= 0
                     else f"⏳ Дедлайн был {abs(left)} дн. назад!")
    parsed = [(i, s, d) for i, s in enumerate(p["stages"])
              for d in [parse_date(s.get("date"))] if d]
    overdue = [(i, s) for i, s, d in parsed if d < today]
    due = [(i, s) for i, s, d in parsed if d == today]
    upcoming = sorted([(i, s, d) for i, s, d in parsed if d > today], key=lambda x: x[2])
    if overdue:
        lines.append("🔴 Время вышло у: " +
                     ", ".join(f"Кубик {i + 1} «{s['title']}»" for i, s in overdue))
    if due:
        lines.append("🟦 Сегодня по плану: " +
                     ", ".join(f"Кубик {i + 1} «{s['title']}»" for i, s in due))
    if upcoming:
        i, s, d = upcoming[0]
        lines.append(f"🔵 Следующий: Кубик {i + 1} «{s['title']}» — до {d.strftime('%d.%m.%Y')}")
    return "\n".join(lines) if lines else "Этапов пока не видно — проверь план через /myplans"


async def check_reminders():
    now = datetime.now(MOSCOW)
    hhmm = now.strftime("%H:%M")
    today = now.date()
    is_morning = now.hour < 15
    plans = load_plans()
    changed = False
    for uid, p in plans.items():
        times = p.get("remind_times") or []
        if not times or hhmm not in times:
            continue
        stamp = f"{today.isoformat()} {hhmm}"
        if p.get("last_remind") == stamp:
            continue
        head = (f"🔔 Доброе утро! План на день ({p.get('subject', '—')}):" if is_morning
                else f"🌙 Вечерняя сверка ({p.get('subject', '—')}): что успел сегодня?")
        try:
            await bot.send_message(int(uid),
                f"{head}\n{overview(p, today)}\n\nМаленький шаг сегодня лучше большого завтра 🧱")
            log.info("Напоминание доставлено: %s в %s", uid, hhmm)
        except Exception:
            log.warning("Не доставилось напоминание для %s:\n%s",
                        uid, traceback.format_exc(limit=1))
            continue
        p["last_remind"] = stamp
        changed = True
    if changed:
        save_plans(plans)


# ---------- запуск ----------
async def giga_selftest():
    try:
        models = await asyncio.to_thread(giga.get_models)
        log.info("Доступные модели: %s", [m.id_ for m in models.data])
    except Exception:
        log.error("Не удалось получить список моделей:\n%s", traceback.format_exc())
    raw = await ask_giga("Ответь одним словом: привет")
    if raw:
        log.info("GigaChat OK — ключ и сеть работают")
    else:
        log.error("GigaChat НЕ ОТВЕЧАЕТ при старте! Проверь GIGA_KEY и интернет.")


async def main():
    await giga_selftest()
    scheduler = AsyncIOScheduler()
    scheduler.add_job(check_reminders, "interval", minutes=1)
    scheduler.start()
    # Стойкость к сетевым сбоям: если связь с Telegram оборвалась,
    # бот ждёт 15 секунд и подключается заново, а не падает с ошибкой.
    while True:
        try:
            log.info("КубикПлан запущен — жду сообщения от Telegram")
            await dp.start_polling(bot)
        except Exception:
            log.error("Соединение с Telegram потеряно — повтор через 15 секунд:\n%s",
                      traceback.format_exc(limit=1))
            await asyncio.sleep(15)


if __name__ == "__main__":
    asyncio.run(main())
