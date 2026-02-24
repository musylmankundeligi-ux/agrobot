"""
╔══════════════════════════════════════════════╗
║  🤖 АГРОБОТ — Мониторинг вакансий            ║
╚══════════════════════════════════════════════╝

Что делает:
- Каждые 30 сек проверяет agropraktika.eu БЕЗ входа
- Если нашёл открытую вакансию — входит под логином и уведомляет
- Следит за Indeed, Reed, Totaljobs, LinkedIn — по подписке
- На каждый сайт подписка отдельно
- Показывает вакансии: название, тип работы, страна, город
- НЕ показывает ссылки на agropraktika если нет открытых вакансий
"""

import asyncio
import logging
import json
import os
import aiohttp
from datetime import datetime
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ConversationHandler, CallbackQueryHandler,
    ContextTypes, filters
)

# ══════════════════════════════════════
# НАСТРОЙКИ
# ══════════════════════════════════════

BOT_TOKEN = os.environ.get("BOT_TOKEN", "ВАШ_ТОКЕН_СЮДА")
CHECK_INTERVAL = 30
DATA_FILE      = "users.json"
AGRO_URL       = "https://agropraktika.eu"

CLOSED_KEYWORDS = [
    "приостановлена", "закрыта", "тимчасово",
    "suspended", "registration closed", "призупинено"
]

ALL_SITES = {
    "agro":      "🇺🇦 Agropraktika",
    "indeed":    "🇺🇸 Indeed",
    "reed":      "🇬🇧 Reed",
    "totaljobs": "🇬🇧 Totaljobs",
    "linkedin":  "🌍 LinkedIn",
}

# ══════════════════════════════════════
# ЛОГИ
# ══════════════════════════════════════

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
    handlers=[
        logging.FileHandler("bot.log"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# ══════════════════════════════════════
# БАЗА ДАННЫХ
# ══════════════════════════════════════

def load_users():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_users(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

users_db = load_users()

# ══════════════════════════════════════
# СОСТОЯНИЯ ДИАЛОГА
# ══════════════════════════════════════
AGRO_EMAIL, AGRO_PASSWORD, CONFIRM = range(3)

# ══════════════════════════════════════
# ВСПОМОГАТЕЛЬНЫЕ
# ══════════════════════════════════════

def get_subs(user):
    return user.get("subscriptions", {s: False for s in ALL_SITES})

def has_credentials(user):
    return bool(user.get("agro_email") and user.get("agro_password"))

# ══════════════════════════════════════
# ПРОВЕРКА AGROPRAKTIKA (без входа)
# ══════════════════════════════════════

async def check_agro_open():
    """
    Проверяет agropraktika.eu через HTTP запрос.
    Возвращает список вакансий БЕЗ надписи 'приостановлена'.
    """
    try:
        # Пробуем несколько страниц
        for url in [f"{AGRO_URL}/vacancies", f"{AGRO_URL}/en/vacancies", AGRO_URL]:
            html = await fetch(url)
            if html and len(html) > 1000:
                break
        if not html:
            return []

        soup        = BeautifulSoup(html, "html.parser")
        open_jobs   = []
        seen_titles = set()

        for block in soup.find_all(["div", "article", "li", "section"]):
            title_el = block.find(["h2", "h3", "h4"])
            if not title_el:
                continue
            title = title_el.get_text(strip=True)
            if len(title) < 5 or title in seen_titles:
                continue

            block_text = block.get_text().lower()
            if any(kw in block_text for kw in CLOSED_KEYWORDS):
                continue

            link = block.find("a", href=True)
            if not link:
                continue

            link_text = link.get_text(strip=True).lower()
            href      = link.get("href", "")

            is_vacancy_link = any(w in href for w in ["vacanc", "vacancy", "job"])
            is_detail_btn   = any(w in link_text for w in ["подробнее", "детальніше", "more"])
            if not is_vacancy_link and not is_detail_btn:
                continue

            seen_titles.add(title)

            full_url = f"{AGRO_URL}{href}" if href.startswith("/") else href or AGRO_URL
            loc_el   = block.find(class_=lambda c: c and "locat" in c.lower() if c else False)
            date_el  = block.find(class_=lambda c: c and ("date" in c.lower() or "start" in c.lower()) if c else False)
            type_el  = block.find(class_=lambda c: c and ("type" in c.lower() or "categ" in c.lower()) if c else False)

            loc_text = loc_el.get_text(strip=True) if loc_el else ""
            parts    = loc_text.replace("(", ",").replace(")", "").split(",")
            city     = parts[0].strip() if parts else ""
            country  = parts[-1].strip() if len(parts) > 1 else "Великобритания"

            open_jobs.append({
                "title":    title,
                "job_type": type_el.get_text(strip=True) if type_el else "Сельское хозяйство",
                "city":     city,
                "country":  country,
                "date":     date_el.get_text(strip=True) if date_el else "",
                "url":      full_url,
            })

        logger.info(f"Agropraktika: {len(open_jobs)} открытых вакансий")
        return open_jobs

    except Exception as e:
        logger.error(f"Ошибка проверки agropraktika: {e}")
        return []

# ══════════════════════════════════════
# ВХОД НА AGROPRAKTIKA (только когда нужно)
# ══════════════════════════════════════

async def login_agro(agro_email, agro_password):
    """
    Входит на agropraktika.eu через HTTP сессию.
    Возвращает (True, "") или (False, "причина")
    """
    try:
        jar     = aiohttp.CookieJar()
        headers = {
            **HEADERS,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer":      AGRO_URL,
            "Origin":       AGRO_URL,
        }

        async with aiohttp.ClientSession(cookie_jar=jar) as session:

            # 1. Загружаем страницу входа — получаем cookies и CSRF
            async with session.get(AGRO_URL, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=15)) as r:
                html = await r.text()

            soup    = BeautifulSoup(html, "html.parser")
            csrf    = ""
            csrf_el = soup.find("input", {"name": "_token"})
            if not csrf_el:
                csrf_el = soup.find("meta", {"name": "csrf-token"})
            if csrf_el:
                csrf = csrf_el.get("value") or csrf_el.get("content") or ""

            logger.info(f"CSRF: {csrf[:20] if csrf else 'не найден'}")

            # 2. Отправляем форму входа
            data = {
                "email":    agro_email,
                "password": agro_password,
            }
            if csrf:
                data["_token"] = csrf

            async with session.post(
                f"{AGRO_URL}/login",
                data=data,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=True
            ) as r:
                result_html = await r.text()
                result_url  = str(r.url)

            logger.info(f"URL после входа: {result_url}")
            result_text = BeautifulSoup(result_html, "html.parser").get_text().lower()

            # Признаки ошибки
            fail_kw = ["невірний", "невірна", "invalid", "incorrect",
                       "these credentials", "не збігається", "wrong"]
            if any(kw in result_text for kw in fail_kw):
                return False, "Неверный email или пароль"

            # URL изменился = вошли
            if "/login" not in result_url and result_url.rstrip("/") != AGRO_URL.rstrip("/"):
                return True, ""

            # Ключевые слова успеха
            success_kw = ["вийти", "logout", "кабінет", "вакансії дня",
                          "особистий", "мій профіль", "dashboard"]
            if any(kw in result_text for kw in success_kw):
                return True, ""

            # 3. Проверяем — может уже авторизованы через cookies
            async with session.get(f"{AGRO_URL}/profile", headers=HEADERS,
                                   timeout=aiohttp.ClientTimeout(total=10),
                                   allow_redirects=False) as r:
                if r.status == 200:
                    return True, ""

            return False, "Не удалось войти. Проверь email и пароль"

    except Exception as e:
        logger.error(f"Ошибка входа: {e}")
        return False, "Ошибка соединения с сайтом"

# ══════════════════════════════════════
# ПАРСИНГ ДРУГИХ САЙТОВ
# ══════════════════════════════════════

HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}

async def fetch(url):
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 200:
                    return await r.text()
    except Exception as e:
        logger.error(f"Ошибка {url}: {e}")
    return None

async def get_indeed_jobs():
    jobs = []
    html = await fetch("https://www.indeed.co.uk/jobs?q=farm+work&l=UK&sort=date")
    if not html:
        return jobs
    soup = BeautifulSoup(html, "html.parser")
    for card in soup.find_all("div", class_=lambda c: c and "job_seen_beacon" in c if c else False)[:5]:
        title   = card.find(["h2", "h3"])
        company = card.find(class_=lambda c: c and "company" in c.lower() if c else False)
        loc     = card.find(class_=lambda c: c and "location" in c.lower() if c else False)
        sal     = card.find(class_=lambda c: c and "salary" in c.lower() if c else False)
        link    = card.find("a", href=True)
        if not title:
            continue
        href     = link["href"] if link else ""
        loc_text = loc.get_text(strip=True) if loc else "UK"
        parts    = loc_text.split(",")
        jobs.append({
            "title":    title.get_text(strip=True),
            "company":  company.get_text(strip=True) if company else "",
            "job_type": "Сельское хозяйство",
            "country":  "Великобритания",
            "city":     parts[0].strip(),
            "salary":   sal.get_text(strip=True) if sal else "",
            "url":      f"https://www.indeed.co.uk{href}" if href.startswith("/") else href,
        })
    return jobs

async def get_reed_jobs():
    jobs = []
    html = await fetch("https://www.reed.co.uk/jobs/farm-jobs")
    if not html:
        return jobs
    soup = BeautifulSoup(html, "html.parser")
    for card in soup.find_all("article", limit=5):
        title   = card.find(["h2", "h3"])
        company = card.find(class_=lambda c: c and "employer" in c.lower() if c else False)
        loc     = card.find(class_=lambda c: c and "location" in c.lower() if c else False)
        sal     = card.find(class_=lambda c: c and "salary" in c.lower() if c else False)
        link    = card.find("a", href=True)
        if not title:
            continue
        href = link["href"] if link else ""
        jobs.append({
            "title":    title.get_text(strip=True),
            "company":  company.get_text(strip=True) if company else "",
            "job_type": "Сельское хозяйство",
            "country":  "Великобритания",
            "city":     (loc.get_text(strip=True) if loc else "UK").split(",")[0].strip(),
            "salary":   sal.get_text(strip=True) if sal else "",
            "url":      f"https://www.reed.co.uk{href}" if href.startswith("/") else href,
        })
    return jobs

async def get_totaljobs_jobs():
    jobs = []
    html = await fetch("https://www.totaljobs.com/jobs/farm-work")
    if not html:
        return jobs
    soup = BeautifulSoup(html, "html.parser")
    for card in soup.find_all(class_=lambda c: c and "job-card" in c.lower() if c else False)[:5]:
        title   = card.find(["h2", "h3", "h4"])
        company = card.find(class_=lambda c: c and "company" in c.lower() if c else False)
        loc     = card.find(class_=lambda c: c and "location" in c.lower() if c else False)
        link    = card.find("a", href=True)
        if not title:
            continue
        href = link["href"] if link else ""
        jobs.append({
            "title":    title.get_text(strip=True),
            "company":  company.get_text(strip=True) if company else "",
            "job_type": "Сельское хозяйство",
            "country":  "Великобритания",
            "city":     (loc.get_text(strip=True) if loc else "UK").split(",")[0].strip(),
            "salary":   "",
            "url":      f"https://www.totaljobs.com{href}" if href.startswith("/") else href,
        })
    return jobs

async def get_linkedin_jobs():
    jobs = []
    html = await fetch("https://www.linkedin.com/jobs/search/?keywords=farm%20worker&sortBy=DD")
    if not html:
        return jobs
    soup = BeautifulSoup(html, "html.parser")
    for card in soup.find_all(class_=lambda c: c and "base-card" in c.lower() if c else False)[:5]:
        title   = card.find(class_=lambda c: c and "title" in c.lower() if c else False)
        company = card.find(class_=lambda c: c and "subtitle" in c.lower() if c else False)
        loc     = card.find(class_=lambda c: c and "location" in c.lower() if c else False)
        link    = card.find("a", href=True)
        if not title:
            continue
        loc_text = loc.get_text(strip=True) if loc else ""
        parts    = loc_text.split(",")
        jobs.append({
            "title":    title.get_text(strip=True),
            "company":  company.get_text(strip=True) if company else "",
            "job_type": "Сельское хозяйство",
            "country":  parts[-1].strip() if len(parts) > 1 else "Великобритания",
            "city":     parts[0].strip(),
            "salary":   "",
            "url":      link["href"] if link else "",
        })
    return jobs

def format_jobs(jobs, site_name):
    if not jobs:
        return f"*{site_name}*\n_Вакансий не найдено_\n\n"
    text = f"*{site_name}* — {len(jobs)} вакансий:\n"
    text += "➖" * 14 + "\n"
    for i, job in enumerate(jobs, 1):
        text += f"\n*{i}. {job.get('title','')}*\n"
        if job.get("job_type"):
            text += f"💼 {job['job_type']}\n"
        if job.get("company"):
            text += f"🏢 {job['company']}\n"
        country = job.get("country", "")
        city    = job.get("city", "")
        if country and city:
            text += f"🌍 {country}  📍 {city}\n"
        elif city:
            text += f"📍 {city}\n"
        if job.get("salary"):
            text += f"💰 {job['salary']}\n"
        if job.get("date"):
            text += f"📅 {job['date']}\n"
        if job.get("url"):
            text += f"🔗 [Открыть вакансию]({job['url']})\n"
        text += "➖" * 14 + "\n"
    return text

# ══════════════════════════════════════
# КЛАВИАТУРЫ
# ══════════════════════════════════════

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Все вакансии сейчас",    callback_data="vacancies_all")],
        [
            InlineKeyboardButton("🇺🇦 Agropraktika", callback_data="vac_agro"),
            InlineKeyboardButton("🇺🇸 Indeed",        callback_data="vac_indeed"),
        ],
        [
            InlineKeyboardButton("🇬🇧 Reed",      callback_data="vac_reed"),
            InlineKeyboardButton("🇬🇧 Totaljobs", callback_data="vac_totaljobs"),
        ],
        [InlineKeyboardButton("🌍 LinkedIn",               callback_data="vac_linkedin")],
        [InlineKeyboardButton("🔔 Управление подписками",  callback_data="manage_subs")],
        [InlineKeyboardButton("👤 Мой профиль",            callback_data="my_profile")],
    ])

def sub_keyboard(user):
    subs = get_subs(user)
    rows = []
    for key, name in ALL_SITES.items():
        icon = "✅" if subs.get(key) else "☑️"
        rows.append([InlineKeyboardButton(f"{icon} {name}", callback_data=f"toggle_{key}")])
    rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="go_home")])
    return InlineKeyboardMarkup(rows)

# ══════════════════════════════════════
# ФОНОВЫЙ МОНИТОРИНГ
# ══════════════════════════════════════

async def monitor(context: ContextTypes.DEFAULT_TYPE):
    global users_db
    users_db = load_users()
    now = datetime.now().strftime("%H:%M %d.%m.%Y")

    has_agro_subs  = any(get_subs(u).get("agro") for u in users_db.values())
    has_other_subs = any(
        any(get_subs(u).get(s) for s in ["indeed", "reed", "totaljobs", "linkedin"])
        for u in users_db.values()
    )

    # Проверяем agropraktika БЕЗ логина
    agro_open = []
    if has_agro_subs:
        agro_open = await check_agro_open()

    # Проверяем другие сайты
    other_jobs = {}
    if has_other_subs:
        results = await asyncio.gather(
            get_indeed_jobs(), get_reed_jobs(),
            get_totaljobs_jobs(), get_linkedin_jobs(),
            return_exceptions=True
        )
        for key, r in zip(["indeed", "reed", "totaljobs", "linkedin"], results):
            other_jobs[key] = r if isinstance(r, list) else []

    # Уведомляем пользователей
    for user_id, user_data in users_db.items():
        subs = get_subs(user_data)
        seen = set(user_data.get("seen_jobs", []))

        # ─ AGROPRAKTIKA ─
        if subs.get("agro") and agro_open:
            new_jobs = []
            for job in agro_open:
                key = f"agro_{job['title'][:30]}"
                if key not in seen:
                    new_jobs.append(job)
                    seen.add(key)

            if not new_jobs:
                continue

            if not has_credentials(user_data):
                try:
                    await context.bot.send_message(
                        chat_id=int(user_id),
                        text="🚨 *Открылась вакансия на Agropraktika!*\n\n⚠️ Укажи логин в профиле.",
                        parse_mode="Markdown",
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton("👤 Профиль", callback_data="my_profile")
                        ]])
                    )
                except Exception as e:
                    logger.error(f"{user_id}: {e}")
                continue

            # Входим только сейчас
            ok, _ = await login_agro(user_data["agro_email"], user_data["agro_password"])

            try:
                if ok:
                    text = f"🚨 *ОТКРЫТЫЕ ВАКАНСИИ НА AGROPRAKTIKA!*\n⏰ {now}\n\n"
                    for i, job in enumerate(new_jobs, 1):
                        text += f"*{i}. {job['title']}*\n"
                        if job.get("job_type"):
                            text += f"💼 {job['job_type']}\n"
                        if job.get("city"):
                            text += f"🌍 {job.get('country','')}  📍 {job['city']}\n"
                        if job.get("date"):
                            text += f"📅 Начало: {job['date']}\n"
                        text += f"🔗 [Нажми Подробнее → Подать заявку]({job['url']})\n\n"
                    text += "⚡ _Не медли — места ограничены!_"
                else:
                    text = (
                        f"🚨 *Открылась вакансия на Agropraktika!*\n⏰ {now}\n\n"
                        "⚠️ Не удалось войти на сайт.\n"
                        "Зайди вручную и подай заявку!"
                    )

                await context.bot.send_message(
                    chat_id=int(user_id), text=text,
                    parse_mode="Markdown", disable_web_page_preview=True,
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🔗 Перейти на сайт", url=AGRO_URL)
                    ]])
                )
                users_db[user_id]["seen_jobs"] = list(seen)[-300:]
                save_users(users_db)
            except Exception as e:
                logger.error(f"agro {user_id}: {e}")

        # ─ ДРУГИЕ САЙТЫ ─
        for site_key, jobs in other_jobs.items():
            if not subs.get(site_key):
                continue
            new_jobs = []
            for job in jobs:
                key = f"{site_key}_{job['title'][:30]}"
                if key not in seen:
                    new_jobs.append(job)
                    seen.add(key)
            if not new_jobs:
                continue
            try:
                text = f"🔔 *Новые вакансии — {ALL_SITES[site_key]}*\n\n"
                for i, job in enumerate(new_jobs[:5], 1):
                    text += f"*{i}. {job.get('title','')}*\n"
                    if job.get("company"):
                        text += f"🏢 {job['company']}\n"
                    if job.get("job_type"):
                        text += f"💼 {job['job_type']}\n"
                    country = job.get("country","")
                    city    = job.get("city","")
                    if country and city:
                        text += f"🌍 {country}  📍 {city}\n"
                    elif city:
                        text += f"📍 {city}\n"
                    if job.get("salary"):
                        text += f"💰 {job['salary']}\n"
                    if job.get("url"):
                        text += f"🔗 [Открыть]({job['url']})\n"
                    text += "\n"
                await context.bot.send_message(
                    chat_id=int(user_id), text=text,
                    parse_mode="Markdown", disable_web_page_preview=True
                )
                users_db[user_id]["seen_jobs"] = list(seen)[-300:]
                save_users(users_db)
            except Exception as e:
                logger.error(f"{site_key} {user_id}: {e}")

# ══════════════════════════════════════
# /start
# ══════════════════════════════════════

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)
    name    = update.effective_user.first_name
    if user_id not in users_db:
        users_db[user_id] = {
            "telegram_name": name,
            "subscriptions": {s: False for s in ALL_SITES},
            "seen_jobs":     []
        }
        save_users(users_db)
    await update.message.reply_text(
        f"👋 Привет, *{name}*!\n\n"
        f"Я слежу за вакансиями на 5 сайтах каждые *30 секунд*.\n\n"
        f"🇺🇦 *Agropraktika* — главный приоритет\n"
        f"🇺🇸 Indeed · 🇬🇧 Reed · 🇬🇧 Totaljobs · 🌍 LinkedIn\n\n"
        f"На каждый сайт подписка *отдельно*!\n\n"
        f"Выбери действие:",
        parse_mode="Markdown",
        reply_markup=main_menu()
    )

# ══════════════════════════════════════
# КНОПКИ
# ══════════════════════════════════════

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query   = update.callback_query
    await query.answer()
    user_id = str(query.from_user.id)
    user    = users_db.get(user_id, {})

    # ПОДПИСКИ
    if query.data == "manage_subs":
        subs   = get_subs(user)
        active = [ALL_SITES[k] for k, v in subs.items() if v]
        status = "\n".join(f"✅ {n}" for n in active) if active else "_Нет активных подписок_"
        await query.message.reply_text(
            f"🔔 *Управление подписками*\n\nНажми чтобы включить или выключить:\n\n{status}",
            parse_mode="Markdown",
            reply_markup=sub_keyboard(user)
        )

    elif query.data.startswith("toggle_"):
        site_key = query.data.replace("toggle_", "")
        if site_key not in ALL_SITES:
            return

        # Agropraktika — сначала нужен логин
        if site_key == "agro" and not has_credentials(user):
            await query.message.reply_text(
                "🔐 Для подписки на Agropraktika нужно войти в аккаунт.\n\n"
                "Введи *email от agropraktika.eu*:",
                parse_mode="Markdown"
            )
            context.user_data["after_login_subscribe"] = True
            return AGRO_EMAIL

        if "subscriptions" not in users_db[user_id]:
            users_db[user_id]["subscriptions"] = {s: False for s in ALL_SITES}

        current = users_db[user_id]["subscriptions"].get(site_key, False)
        users_db[user_id]["subscriptions"][site_key] = not current
        save_users(users_db)

        icon = "✅ включены" if not current else "☑️ выключены"
        await query.message.reply_text(f"{ALL_SITES[site_key]} — уведомления {icon}!")

        updated = users_db[user_id]
        subs    = get_subs(updated)
        active  = [ALL_SITES[k] for k, v in subs.items() if v]
        status  = "\n".join(f"✅ {n}" for n in active) if active else "_Нет активных подписок_"
        await query.message.reply_text(
            f"🔔 *Активные подписки:*\n\n{status}",
            parse_mode="Markdown",
            reply_markup=sub_keyboard(updated)
        )

    # ВСЕ ВАКАНСИИ
    elif query.data == "vacancies_all":
        await query.message.reply_text("🔍 Ищу вакансии... ⏳ подожди")
        agro_jobs = await check_agro_open()
        results   = await asyncio.gather(
            get_indeed_jobs(), get_reed_jobs(),
            get_totaljobs_jobs(), get_linkedin_jobs(),
            return_exceptions=True
        )
        if agro_jobs:
            text = f"🟢 *Agropraktika — {len(agro_jobs)} открытых!*\n\n"
            for i, job in enumerate(agro_jobs, 1):
                text += f"*{i}. {job['title']}*\n"
                if job.get("job_type"):
                    text += f"💼 {job['job_type']}\n"
                if job.get("city"):
                    text += f"🌍 {job.get('country','')}  📍 {job['city']}\n"
                if job.get("date"):
                    text += f"📅 {job['date']}\n"
                text += f"🔗 [Открыть]({job['url']})\n\n"
            await query.message.reply_text(text, parse_mode="Markdown", disable_web_page_preview=True)
        for key, jobs in zip(["indeed","reed","totaljobs","linkedin"], results):
            if isinstance(jobs, list) and jobs:
                await query.message.reply_text(
                    format_jobs(jobs, ALL_SITES[key]),
                    parse_mode="Markdown", disable_web_page_preview=True
                )
        await query.message.reply_text("Выбери действие:", reply_markup=main_menu())

    # AGROPRAKTIKA
    elif query.data == "vac_agro":
        await query.message.reply_text("🔍 Проверяю agropraktika.eu... ⏳")
        jobs = await check_agro_open()
        if jobs:
            text = f"🟢 *{len(jobs)} открытых вакансий!*\n\n"
            for i, job in enumerate(jobs, 1):
                text += f"*{i}. {job['title']}*\n"
                if job.get("job_type"):
                    text += f"💼 {job['job_type']}\n"
                if job.get("city"):
                    text += f"🌍 {job.get('country','')}  📍 {job['city']}\n"
                if job.get("date"):
                    text += f"📅 {job['date']}\n"
                text += f"🔗 [Открыть]({job['url']})\n\n"
            await query.message.reply_text(text, parse_mode="Markdown", disable_web_page_preview=True)
        else:
            await query.message.reply_text(
                "🔴 *Agropraktika* — открытых вакансий нет\n"
                "_Подпишись — уведомлю как только появятся!_",
                parse_mode="Markdown"
            )
        await query.message.reply_text("Выбери действие:", reply_markup=main_menu())

    elif query.data == "vac_indeed":
        await query.message.reply_text("🔍 Indeed...")
        jobs = await get_indeed_jobs()
        await query.message.reply_text(format_jobs(jobs, "🇺🇸 Indeed"), parse_mode="Markdown", disable_web_page_preview=True)
        await query.message.reply_text("Выбери действие:", reply_markup=main_menu())

    elif query.data == "vac_reed":
        await query.message.reply_text("🔍 Reed...")
        jobs = await get_reed_jobs()
        await query.message.reply_text(format_jobs(jobs, "🇬🇧 Reed"), parse_mode="Markdown", disable_web_page_preview=True)
        await query.message.reply_text("Выбери действие:", reply_markup=main_menu())

    elif query.data == "vac_totaljobs":
        await query.message.reply_text("🔍 Totaljobs...")
        jobs = await get_totaljobs_jobs()
        await query.message.reply_text(format_jobs(jobs, "🇬🇧 Totaljobs"), parse_mode="Markdown", disable_web_page_preview=True)
        await query.message.reply_text("Выбери действие:", reply_markup=main_menu())

    elif query.data == "vac_linkedin":
        await query.message.reply_text("🔍 LinkedIn...")
        jobs = await get_linkedin_jobs()
        await query.message.reply_text(format_jobs(jobs, "🌍 LinkedIn"), parse_mode="Markdown", disable_web_page_preview=True)
        await query.message.reply_text("Выбери действие:", reply_markup=main_menu())

    # ПРОФИЛЬ
    elif query.data == "my_profile":
        subs      = get_subs(user)
        active    = [ALL_SITES[k] for k, v in subs.items() if v]
        subs_text = "\n".join(f"✅ {n}" for n in active) if active else "_Нет активных подписок_"
        login_st  = f"✅ {user.get('agro_email','')}" if has_credentials(user) else "❌ Не указан"
        await query.message.reply_text(
            f"👤 *Мой профиль*\n\n"
            f"🔐 Логин Agropraktika: {login_st}\n\n"
            f"🔔 *Подписки:*\n{subs_text}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Изменить логин/пароль", callback_data="fill_profile")],
                [InlineKeyboardButton("🔔 Управление подписками",  callback_data="manage_subs")],
                [InlineKeyboardButton("🏠 Главное меню",           callback_data="go_home")],
            ])
        )

    elif query.data == "fill_profile":
        await query.message.reply_text("🔐 Введи *email от agropraktika.eu*:", parse_mode="Markdown")
        return AGRO_EMAIL

    elif query.data == "go_home":
        await query.message.reply_text("Главное меню:", reply_markup=main_menu())

# ══════════════════════════════════════
# ДИАЛОГ — ЛОГИН И ПАРОЛЬ
# ══════════════════════════════════════

async def get_agro_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    email = update.message.text.strip()
    if "@" not in email or "." not in email:
        await update.message.reply_text("❌ Неверный email. Попробуй снова:")
        return AGRO_EMAIL
    context.user_data["agro_email"] = email
    await update.message.reply_text(
        "🔑 Введи *пароль от agropraktika.eu*:\n\n"
        "⚠️ _Пароль хранится только на твоём устройстве_",
        parse_mode="Markdown"
    )
    return AGRO_PASSWORD

async def get_agro_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    password = update.message.text.strip()
    context.user_data["agro_password"] = password
    email    = context.user_data.get("agro_email", "")

    await update.message.reply_text("🔄 Проверяю логин и пароль... подожди 30 секунд ⏳")

    success, error = await login_agro(email, password)

    if not success:
        await update.message.reply_text(
            f"❌ *{error}*\n\nПопробуй снова.\nВведи *email от agropraktika.eu*:",
            parse_mode="Markdown"
        )
        return AGRO_EMAIL

    await update.message.reply_text(
        f"✅ *Вход успешный!*\n\n"
        f"📧 {email}\n"
        f"🔑 {'*' * len(password)}\n\n"
        f"Сохранить?",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Сохранить", callback_data="confirm_yes"),
            InlineKeyboardButton("❌ Заново",    callback_data="confirm_no"),
        ]])
    )
    return CONFIRM

async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query   = update.callback_query
    await query.answer()
    user_id = str(query.from_user.id)

    if query.data == "confirm_yes":
        data = {k: v for k, v in context.user_data.items() if k != "after_login_subscribe"}
        users_db[user_id].update(data)

        if context.user_data.get("after_login_subscribe"):
            if "subscriptions" not in users_db[user_id]:
                users_db[user_id]["subscriptions"] = {s: False for s in ALL_SITES}
            users_db[user_id]["subscriptions"]["agro"] = True
            save_users(users_db)
            await query.message.reply_text(
                "✅ *Готово!*\n\n"
                "Логин сохранён и подписка на *Agropraktika* включена!\n\n"
                "Проверяю сайт каждые 30 секунд. "
                "Как только появится открытая вакансия — сразу пришлю уведомление! 🔔",
                parse_mode="Markdown",
                reply_markup=main_menu()
            )
        else:
            save_users(users_db)
            await query.message.reply_text("✅ *Данные сохранены!*", parse_mode="Markdown", reply_markup=main_menu())
    else:
        await query.message.reply_text("Введи *email от agropraktika.eu*:", parse_mode="Markdown")
        return AGRO_EMAIL

    return ConversationHandler.END

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Отменено.", reply_markup=main_menu())
    return ConversationHandler.END

# ══════════════════════════════════════
# ЗАПУСК
# ══════════════════════════════════════

def main():
    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(button_handler, pattern="^fill_profile$"),
            CallbackQueryHandler(button_handler, pattern="^toggle_agro$"),
        ],
        states={
            AGRO_EMAIL:    [MessageHandler(filters.TEXT & ~filters.COMMAND, get_agro_email)],
            AGRO_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_agro_password)],
            CONFIRM:       [CallbackQueryHandler(confirm, pattern="^confirm_")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(button_handler))

    app.job_queue.run_repeating(monitor, interval=CHECK_INTERVAL, first=15)

    logger.info("🤖 Бот запущен!")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
