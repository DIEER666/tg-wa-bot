#!/usr/bin/env python3
# tg_wa_scheduler.py
"""
Telegram -> WhatsApp scheduler (Python + Selenium)

Зависимости:
pip install python-telegram-bot==13.14 selenium webdriver-manager apscheduler

Примечания:
- Требуется Google Chrome (или Chromium) на машине.
- webdriver-manager скачает chromedriver автоматически.
- При первом запуске откройте браузер и отсканируйте QR в web.whatsapp.com.
- Папка профиля браузера (wa_profile) сохраняет сессию.
"""

import os
import time
import logging
import sqlite3
from datetime import datetime, timedelta
from threading import Thread

from selenium import webdriver
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.by import By
from selenium.common.exceptions import (
    NoSuchElementException, WebDriverException, StaleElementReferenceException, TimeoutException
)
from webdriver_manager.chrome import ChromeDriverManager
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.chrome.options import Options
from apscheduler.schedulers.background import BackgroundScheduler

from telegram.ext import Updater, CommandHandler, MessageHandler, Filters
from pytz import timezone

# -------------- Конфигурация --------------
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")  # обязательно установить
DB_PATH = os.path.join(os.getcwd(), "bot.db")
LOG_PATH = os.path.join(os.getcwd(), "bot.log")
WA_PROFILE_DIR = os.path.join(os.getcwd(), "wa_profile")  # где хранится сессия браузера
CHROME_HEADLESS = False  # при debugging можно False, headless иногда мешает QR/взаимодействию
# -----------------------------------------

# Логирование
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

if not TELEGRAM_TOKEN:
    logger.error("Установите переменную окружения TELEGRAM_BOT_TOKEN")
    exit(1)

# --- БД ---
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
cur = conn.cursor()
cur.execute("""
CREATE TABLE IF NOT EXISTS groups (
    telegram_chat_id TEXT PRIMARY KEY,
    wa_group_name TEXT
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_chat_id TEXT,
    wa_group_name TEXT,
    message TEXT,
    send_at INTEGER,
    created_at INTEGER
)
""")
conn.commit()

# --- WhatsApp (Selenium) ---
class WhatsAppClient:
    def __init__(self, profile_dir=WA_PROFILE_DIR, headless=CHROME_HEADLESS):
        self.profile_dir = profile_dir
        self.headless = headless
        self.driver = None
        self.ready = False

    def start(self):
        options = Options()
        # сохраняем профиль (чтобы хранить сессию)
        options.add_argument(f"--user-data-dir={self.profile_dir}")
        # Некоторые опции, полезные на серверах
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        # Не выключаем безопасность SSL и т.д.
        if self.headless:
            options.add_argument("--headless=new")  # new headless for modern chrome
            options.add_argument("--window-size=1920,1080")

        try:
            service = ChromeService(ChromeDriverManager().install())
            self.driver = webdriver.Chrome(service=service, options=options)
            logger.info("Chrome launched for WhatsApp Web")
        except WebDriverException as e:
            logger.exception("Не удалось запустить Chrome/Chromedriver: %s", e)
            raise

        # Открываем web.whatsapp.com
        self.driver.get("https://web.whatsapp.com/")
        logger.info("Открыт web.whatsapp.com — ожидаем авторизацию (QR если нужен)...")
        # Ждём авторизации: на странице при успешном входе появляется чат-лист
        self.wait_until_ready(timeout=120)

    def wait_until_ready(self, timeout=120):
        # timeout в секундах — ожидаем появления элемента chat list
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
        try:
            WebDriverWait(self.driver, timeout).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='grid'], div[data-testid='chat-list']"))
            )
            self.ready = True
            logger.info("WhatsApp Web готов (выполнен вход).")
        except TimeoutException:
            # возможно пользователь не успел отсканировать QR
            logger.warning("Авторизация в WhatsApp Web не завершена за %s секунд. Проверьте окно браузера и отсканируйте QR.", timeout)
            # здесь можно оставить браузер открытым и ждать позже — но пометим ready False
            self.ready = False

    def ensure_ready(self):
        if self.driver is None:
            self.start()
        if not self.ready:
            # попытаемся ещё раз дождаться готовности
            self.wait_until_ready(timeout=60)
        return self.ready

    def find_and_open_chat(self, group_name, timeout=15):
        """
        Поиск группы через поле поиска и открытие чата. Возвращает True если найдено и открыто.
        """
        if not self.ensure_ready():
            raise RuntimeError("WhatsApp client not ready (не выполнен вход)")

        try:
            # 1) Найти поле поиска чатов
            # Структура WebWhatsApp может меняться; пробуем несколько селекторов.
            search_selectors = [
                "div[title='Search input textbox']",  # иногда встречается
                "div[contenteditable='true'][data-tab='3']",  # old
                "div[contenteditable='true'][data-tab='3']",
                "div[contenteditable='true']"  # fallback
            ]
            search_input = None
            for sel in search_selectors:
                try:
                    elems = self.driver.find_elements(By.CSS_SELECTOR, sel)
                    if elems:
                        # берём первый подходящий
                        search_input = elems[0]
                        break
                except Exception:
                    continue

            if search_input is None:
                # ещё один вариант: искать по xpath на input с placeholder
                try:
                    search_input = self.driver.find_element(By.XPATH, "//div[@contenteditable='true' and @data-tab]")
                except Exception:
                    pass

            if search_input is None:
                logger.warning("Поиск: не удалось найти поле поиска чатов (селекторы устарели).")
                return False

            # очистить поле поиска (select all + backspace)
            try:
                search_input.click()
                # выделяем и удаляем
                search_input.send_keys(Keys.CONTROL + "a")
                search_input.send_keys(Keys.DELETE)
            except Exception:
                pass

            time.sleep(0.4)
            search_input.send_keys(group_name)
            time.sleep(1.0)  # дать время на результаты поиска

            # Ищем элемент чата с названием (span[@title='Name'])
            try:
                xpath = f"//span[@title=\"{group_name}\"]"
                el = self.driver.find_element(By.XPATH, xpath)
                # прокликиваем родительский элемент, чтобы открыть чат
                el.click()
                time.sleep(0.6)
                logger.info("Чат найден и открыт: %s", group_name)
                return True
            except NoSuchElementException:
                logger.info("Группа '%s' не найдена через поиск.", group_name)
                return False

        except Exception as e:
            logger.exception("Ошибка при поиске/открытии чата: %s", e)
            return False

    def send_message_to_open_chat(self, message):
        """
        Предполагается, что нужный чат открыт. Отправляет текст.
        """
        if not self.ensure_ready():
            raise RuntimeError("WhatsApp client not ready")

        try:
            # Найти поле ввода сообщения
            # Селектор может быть: div[contenteditable='true'][data-tab='10']
            possible = [
                "div[contenteditable='true'][data-tab='10']",
                "div[contenteditable='true'][data-tab='6']",
                "div[title='Type a message']",
                "div[contenteditable='true']"
            ]
            input_el = None
            for sel in possible:
                try:
                    els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                    if els:
                        # Выбираем последнее/первый подходящий
                        input_el = els[-1]
                        break
                except Exception:
                    continue

            if input_el is None:
                logger.warning("Не удалось найти поле ввода сообщения (селекторы устарели).")
                return False

            # Вводим сообщение
            input_el.click()
            time.sleep(0.1)
            # Вставка через JS иногда более надежна:
            self.driver.execute_script("arguments[0].innerHTML = arguments[1];", input_el, message.replace('\n', '<br>'))
            input_el.send_keys(Keys.ENTER)
            time.sleep(0.4)
            logger.info("Сообщение отправлено.")
            return True
        except Exception as e:
            logger.exception("Ошибка при отправке сообщения: %s", e)
            return False

    def send_message_to_group(self, group_name, message):
        ok = self.find_and_open_chat(group_name)
        if not ok:
            raise RuntimeError(f"Группа '{group_name}' не найдена в WhatsApp.")
        return self.send_message_to_open_chat(message)

    def stop(self):
        try:
            if self.driver:
                self.driver.quit()
                logger.info("Chrome закрыт.")
        except Exception:
            pass

# экземпляр клиента
wa = WhatsAppClient()

# Запуск Selenium в отдельном потоке (чтобы не блокировать telegram bot)
def start_whatsapp_client_bg():
    try:
        wa.start()
    except Exception as e:
        logger.exception("WhatsApp client failed to start: %s", e)

t = Thread(target=start_whatsapp_client_bg, daemon=True)
t.start()

# --- Функции планировщика и DB ---
def get_next_midnight_timestamp_ms():
    d = datetime.now() + timedelta(days=1)
    dt = datetime(d.year, d.month, d.day, 0, 0, 0)
    return int(dt.timestamp() * 1000)

def schedule_message_store(telegram_chat_id, wa_group_name, message_text):
    send_at = get_next_midnight_timestamp_ms()
    created_at = int(time.time() * 1000)
    cur.execute(
        "INSERT INTO schedules (telegram_chat_id, wa_group_name, message, send_at, created_at) VALUES (?, ?, ?, ?, ?)",
        (str(telegram_chat_id), wa_group_name, message_text, send_at, created_at)
    )
    conn.commit()
    logger.info("Запланировано сообщение в группу '%s' на %s", wa_group_name, datetime.fromtimestamp(send_at/1000).isoformat())

def send_due_messages_and_cleanup(bot_updater=None):
    now_ms = int(time.time() * 1000)
    cur.execute("SELECT id, telegram_chat_id, wa_group_name, message FROM schedules WHERE send_at <= ?", (now_ms,))
    rows = cur.fetchall()
    if not rows:
        logger.info("Нет запланированных сообщений для отправки.")
        return

    logger.info("Найдено %d сообщений для отправки.", len(rows))
    for r in rows:
        _id, telegram_chat_id, wa_group_name, message = r
        try:
            if not wa.ensure_ready():
                raise RuntimeError("WhatsApp клиент не готов (не выполнен вход).")
            wa.send_message_to_group(wa_group_name, message)
            # удалить после успешной отправки
            cur.execute("DELETE FROM schedules WHERE id = ?", (_id,))
            conn.commit()
            logger.info("Сообщение id=%s успешно отправлено и удалено из очереди.", _id)
        except Exception as e:
            logger.exception("Ошибка при отправке запланированного сообщения id=%s: %s", _id, e)
            # оповещаем в Telegram того, кто запланировал (если возможно)
            try:
                if bot_updater:
                    bot_updater.bot.send_message(chat_id=int(telegram_chat_id),
                                                 text=f"Ошибка при отправке запланированного сообщения (id={_id}): {e}")
            except Exception as send_notify_err:
                logger.exception("Не удалось уведомить пользователя в Telegram: %s", send_notify_err)

# --- Telegram bot handlers ---
def start_cmd(update, context):
    update.message.reply_text(
        "Привет! Я бот, который отправляет сообщения в WhatsApp-группу по расписанию.\n\n"
        "Команды:\n"
        "/setgroup [group_name] - привязать WhatsApp-группу по названию\n"
        "/schedule [text] - запланировать отправку текста на 00:00 следующего дня\n"
    )

def setgroup_cmd(update, context):
    args = context.args
    if not args:
        update.message.reply_text("Использование: /setgroup [group_name]")
        return
    group_name = " ".join(args).strip()
    chat_id = str(update.effective_chat.id)

    # просто сохраняем имя группы; при отправке будем искать группу в WA
    cur.execute("INSERT OR REPLACE INTO groups (telegram_chat_id, wa_group_name) VALUES (?, ?)", (chat_id, group_name))
    conn.commit()
    update.message.reply_text(f"Сохранено: группа '{group_name}'.\n(При первой отправке убедитесь, что бот авторизован в нужной учетной записи WhatsApp.)")
    logger.info("Telegram chat %s установил группу '%s'", chat_id, group_name)

def schedule_cmd(update, context):
    text = " ".join(context.args).strip()
    if not text:
        update.message.reply_text("Использование: /schedule [text]")
        return
    chat_id = str(update.effective_chat.id)
    cur.execute("SELECT wa_group_name FROM groups WHERE telegram_chat_id = ?", (chat_id,))
    row = cur.fetchone()
    if not row:
        update.message.reply_text("Группа не настроена. Сначала используйте /setgroup [group_name].")
        return
    wa_group_name = row[0]
    schedule_message_store(chat_id, wa_group_name, text)
    send_at_ms = get_next_midnight_timestamp_ms()
    update.message.reply_text(f"Задача создана — сообщение будет отправлено в группу '{wa_group_name}' в {datetime.fromtimestamp(send_at_ms/1000).isoformat()}")
    logger.info("Пользователь %s запланировал сообщение в '%s' на %s", chat_id, wa_group_name, datetime.fromtimestamp(send_at_ms/1000).isoformat())

# для отладки: команда показать очереди
def list_cmd(update, context):
    chat_id = str(update.effective_chat.id)
    cur.execute("SELECT id, message, send_at FROM schedules WHERE telegram_chat_id = ? ORDER BY send_at", (chat_id,))
    rows = cur.fetchall()
    if not rows:
        update.message.reply_text("У вас нет запланированных сообщений.")
        return
    lines = []
    for r in rows:
        _id, message, send_at = r
        when = datetime.fromtimestamp(send_at/1000).isoformat()
        lines.append(f"id={_id} at {when}\n{message}\n")
    update.message.reply_text("\n\n".join(lines))

# --- Запуск telegram bot и планировщика ---
def main():
    updater = Updater(TELEGRAM_TOKEN, use_context=True)
    dp = updater.dispatcher

    dp.add_handler(CommandHandler("start", start_cmd))
    dp.add_handler(CommandHandler("setgroup", setgroup_cmd, pass_args=True))
    dp.add_handler(CommandHandler("schedule", schedule_cmd, pass_args=True))
    dp.add_handler(CommandHandler("list", list_cmd))

    # Запускаем планировщик: ежедневно в 00:00
    scheduler = BackgroundScheduler(timezone=timezone("Europe/Moscow"))
    # cron: midnight
    scheduler.add_job(lambda: send_due_messages_and_cleanup(updater), 'cron', hour=0, minute=0)
    scheduler.start()

    # На старте — выполнить проверку раз (чтобы отправить "пропущенные" сообщения)
    # Даем немного времени, чтобы Selenium успел стартовать и пройти авторизацию
    def delayed_check():
        time.sleep(10)
        try:
            send_due_messages_and_cleanup(updater)
        except Exception as e:
            logger.exception("Ошибка при первоначальной отправке: %s", e)

    Thread(target=delayed_check, daemon=True).start()

    # Запускаем телеграм-бота (блокирующая)
    updater.start_polling()
    logger.info("Telegram bot started. Ожидание команд.")
    updater.idle()

    # при остановке
    scheduler.shutdown(wait=False)
    wa.stop()
    conn.close()

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Остановка вручную.")
        wa.stop()
        conn.close()
