#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Телеграм-бот для очистки файлового хранилища аккаунта ChatGPT / OpenAI.

Сценарий работы:

1. Пользователь отправляет боту .txt (или .json) с содержимым страницы
   https://chatgpt.com/api/auth/session — бот сам достаёт оттуда ``accessToken``.
   Можно прислать и просто сам токен текстом.
2. Бот проверяет токен, читает список файлов и показывает, что нашёл.
3. Пользователь нажимает кнопку — бот удаляет файлы и пишет прогресс
   («удалено 34 из 120»), а в конце — итоговый отчёт.

Особенности:

* доступ только для Telegram ID из ``BOT_ALLOWED_USERS`` (без списка бот
  никого не пускает — иначе чужой человек может воспользоваться ботом);
* токен живёт только в оперативной памяти, стирается после работы и по
  таймауту; сообщение с токеном бот удаляет из чата;
* токен никогда не попадает в логи (маскируется);
* зависимостей нет — только стандартная библиотека Python 3.9+.

Запуск::

    BOT_TOKEN=123:ABC BOT_ALLOWED_USERS=111111111 python3 chatgpt_cleanup_bot.py
"""

from __future__ import annotations

import concurrent.futures
import html
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

# --- подключаем модуль очистки (лежит рядом или в ../scripts) ---------------
_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (_HERE, os.path.join(_HERE, "..", "scripts"), os.path.join(_HERE, "scripts")):
    if os.path.isfile(os.path.join(_candidate, "chatgpt_storage_cleanup.py")):
        sys.path.insert(0, os.path.abspath(_candidate))
        break
import chatgpt_storage_cleanup as cleanup  # noqa: E402

LOG = logging.getLogger("cleanup-bot")

POLL_TIMEOUT = 50           # long polling, с
SESSION_TTL = 30 * 60       # сколько живёт распознанный токен в памяти, с
MAX_DOC_SIZE = 256 * 1024   # ограничение на присланный файл
PROGRESS_INTERVAL = 2.5     # как часто редактировать сообщение с прогрессом, с
PREVIEW_LIMIT = 15          # сколько файлов показать в списке
DELETE_WORKERS = 3
DELETE_DELAY = 0.1

TOKEN_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{20,}|ey[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-.]{20,})")

WELCOME = (
    "👋 Привет! Я чищу файловое хранилище аккаунта ChatGPT/OpenAI.\n\n"
    "<b>Как пользоваться</b>\n"
    "1. Откройте <code>https://chatgpt.com/api/auth/session</code> в браузере, "
    "где вы залогинены.\n"
    "2. Сохраните страницу в .txt (или скопируйте её содержимое) и пришлите мне файл.\n"
    "3. Я покажу, сколько файлов нашёл, и спрошу подтверждение.\n\n"
    "Можно прислать и ключ платформы <code>sk-...</code> — тогда я почищу файлы "
    "OpenAI Platform API.\n\n"
    "🔒 Токен я держу только в памяти, стираю после работы и удаляю ваше сообщение "
    "с ним из чата. Токен сессии живёт около часа — если истёк, пришлите новый.\n\n"
    "Команды: /files — показать список, /cancel — сбросить, /help — эта справка."
)


# --------------------------------------------------------------------------- #
# Telegram API
# --------------------------------------------------------------------------- #


class TelegramError(RuntimeError):
    def __init__(self, message: str, code: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code


class TelegramApi:
    """Минимальный клиент Bot API на стандартной библиотеке."""

    BASE = "https://api.telegram.org"

    def __init__(self, token: str, *, timeout: float = 70.0, retries: int = 4) -> None:
        self._token = token
        self.timeout = timeout
        self.retries = retries

    def mask(self, text: str) -> str:
        return text.replace(self._token, "<bot-token>")

    def call(self, method: str, *, ignore_errors: bool = False, **params: Any) -> Any:
        url = f"{self.BASE}/bot{self._token}/{method}"
        payload = {k: v for k, v in params.items() if v is not None}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}

        for attempt in range(self.retries + 1):
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode("utf-8")).get("result")
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    parsed = {}
                description = parsed.get("description", raw[:200])
                retry_after = (parsed.get("parameters") or {}).get("retry_after")
                if retry_after and attempt < self.retries:
                    time.sleep(float(retry_after) + 0.5)
                    continue
                if exc.code >= 500 and attempt < self.retries:
                    time.sleep(2.0 ** attempt)
                    continue
                if ignore_errors:
                    LOG.debug("%s: %s", method, description)
                    return None
                raise TelegramError(f"{method}: {description}", exc.code)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < self.retries:
                    time.sleep(2.0 ** attempt)
                    continue
                if ignore_errors:
                    return None
                raise TelegramError(f"{method}: сеть недоступна: {self.mask(str(exc))}") from exc
        return None

    def download(self, file_id: str, *, limit: int = MAX_DOC_SIZE) -> bytes:
        info = self.call("getFile", file_id=file_id)
        path = (info or {}).get("file_path")
        if not path:
            raise TelegramError("не удалось получить файл")
        url = f"{self.BASE}/file/bot{self._token}/{path}"
        request = urllib.request.Request(url, headers={"User-Agent": "cleanup-bot"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return response.read(limit + 1)[: limit + 1]

    # --- удобные обёртки ---------------------------------------------------

    def send(self, chat_id: int, text: str, **kwargs: Any) -> Optional[dict]:
        return self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            **kwargs,
        )

    def edit(self, chat_id: int, message_id: int, text: str, **kwargs: Any) -> Any:
        return self.call(
            "editMessageText",
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            ignore_errors=True,
            **kwargs,
        )

    def delete_message(self, chat_id: int, message_id: int) -> None:
        self.call("deleteMessage", chat_id=chat_id, message_id=message_id, ignore_errors=True)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call(
            "answerCallbackQuery", callback_query_id=callback_id, text=text, ignore_errors=True
        )


# --------------------------------------------------------------------------- #
# Сессии
# --------------------------------------------------------------------------- #


@dataclass
class Session:
    """Распознанный токен и список файлов одного пользователя."""

    sid: str
    token: str = field(repr=False)
    backend: str
    files: list = field(default_factory=list)
    created: float = field(default_factory=time.time)
    busy: bool = False

    @property
    def expired(self) -> bool:
        return time.time() - self.created > SESSION_TTL

    def burn(self) -> None:
        """Затирает токен в памяти."""
        self.token = ""
        self.files = []


def extract_token(text: str) -> Optional[str]:
    """Достаёт токен из JSON страницы /api/auth/session или из простого текста."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        for key in ("accessToken", "access_token", "token", "api_key"):
            value = parsed.get(key)
            if isinstance(value, str) and len(value) > 20:
                return value.strip()
    match = re.search(r'"access_?[Tt]oken"\s*:\s*"([^"]{20,})"', text)
    if match:
        return match.group(1)
    match = TOKEN_RE.search(text)
    if match:
        return match.group(1)
    single = text.split()[0] if text.split() else ""
    if len(single) > 40 and " " not in text.strip():
        return single
    return None


def esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


# --------------------------------------------------------------------------- #
# Бот
# --------------------------------------------------------------------------- #


class CleanupBot:
    def __init__(self, api: TelegramApi, allowed: set[int], *, workers: int = 4) -> None:
        self.api = api
        self.allowed = allowed
        self.sessions: dict[int, Session] = {}
        self.lock = threading.Lock()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        self._offset = 0
        self._stop = threading.Event()

    # --- жизненный цикл ----------------------------------------------------

    def run(self) -> None:
        try:
            me = self.api.call("getMe") or {}
        except TelegramError as exc:
            # сеть может подняться позже — не падаем, а идём в цикл опроса
            LOG.error("getMe: %s", exc)
            me = {}
        LOG.info("Бот @%s запущен. Разрешённые ID: %s", me.get("username", "?"),
                 ", ".join(map(str, sorted(self.allowed))) or "— (никто)")
        while not self._stop.is_set():
            try:
                updates = self.api.call(
                    "getUpdates",
                    offset=self._offset,
                    timeout=POLL_TIMEOUT,
                    allowed_updates=["message", "callback_query"],
                ) or []
            except TelegramError as exc:
                LOG.error("getUpdates: %s", exc)
                time.sleep(5)
                continue
            for update in updates:
                self._offset = max(self._offset, update.get("update_id", 0) + 1)
                self.pool.submit(self._safe_dispatch, update)
            self._expire_sessions()

    def stop(self) -> None:
        self._stop.set()

    def _safe_dispatch(self, update: dict) -> None:
        try:
            self.dispatch(update)
        except Exception as exc:  # noqa: BLE001 - бот не должен падать из-за одного апдейта
            LOG.exception("ошибка обработки апдейта: %s", self.api.mask(str(exc)))

    def _expire_sessions(self) -> None:
        with self.lock:
            for user_id, session in list(self.sessions.items()):
                if session.expired and not session.busy:
                    session.burn()
                    del self.sessions[user_id]

    # --- маршрутизация -----------------------------------------------------

    def dispatch(self, update: dict) -> None:
        if "message" in update:
            self.on_message(update["message"])
        elif "callback_query" in update:
            self.on_callback(update["callback_query"])

    def allowed_user(self, chat_id: int, user_id: int) -> bool:
        if user_id in self.allowed:
            return True
        LOG.warning("отказ в доступе: user_id=%s", user_id)
        self.api.send(
            chat_id,
            "⛔️ Доступ запрещён.\n\nВаш Telegram ID: <code>{}</code>\n"
            "Владелец бота может добавить его в <code>BOT_ALLOWED_USERS</code>.".format(user_id),
        )
        return False

    def on_message(self, message: dict) -> None:
        chat_id = message["chat"]["id"]
        user_id = (message.get("from") or {}).get("id", 0)
        if not self.allowed_user(chat_id, user_id):
            return

        text = (message.get("text") or message.get("caption") or "").strip()
        document = message.get("document")

        if text.startswith("/"):
            self.on_command(chat_id, user_id, text.split()[0].split("@")[0])
            return

        if document:
            self.on_document(chat_id, user_id, message)
            return

        if text and extract_token(text):
            self.api.delete_message(chat_id, message["message_id"])
            self.start_session(chat_id, user_id, text)
            return

        self.api.send(chat_id, WELCOME)

    def on_command(self, chat_id: int, user_id: int, command: str) -> None:
        if command in ("/start", "/help"):
            self.api.send(chat_id, WELCOME + f"\n\nВаш Telegram ID: <code>{user_id}</code>")
        elif command == "/cancel":
            with self.lock:
                session = self.sessions.pop(user_id, None)
            if session:
                session.burn()
            self.api.send(chat_id, "🧹 Токен стёрт из памяти.")
        elif command == "/files":
            session = self.get_session(user_id)
            if not session:
                self.api.send(chat_id, "Сначала пришлите файл с токеном.")
            else:
                self.api.send(chat_id, self.render_summary(session), reply_markup=self.keyboard(session))
        else:
            self.api.send(chat_id, "Не знаю такой команды. /help")

    def on_document(self, chat_id: int, user_id: int, message: dict) -> None:
        document = message["document"]
        name = document.get("file_name", "файл")
        if (document.get("file_size") or 0) > MAX_DOC_SIZE:
            self.api.send(chat_id, f"Файл «{esc(name)}» слишком большой — жду .txt с токеном.")
            return
        try:
            raw = self.api.download(document["file_id"])
        except TelegramError as exc:
            self.api.send(chat_id, f"Не смог скачать файл: {esc(exc)}")
            return
        # сообщение с токеном в чате не храним
        self.api.delete_message(chat_id, message["message_id"])
        self.start_session(chat_id, user_id, raw.decode("utf-8", "replace"))

    # --- работа с хранилищем ----------------------------------------------

    def get_session(self, user_id: int) -> Optional[Session]:
        with self.lock:
            session = self.sessions.get(user_id)
            if session and session.expired:
                session.burn()
                del self.sessions[user_id]
                return None
            return session

    def start_session(self, chat_id: int, user_id: int, raw_text: str) -> None:
        token = extract_token(raw_text)
        if not token:
            self.api.send(
                chat_id,
                "😕 Не нашёл токен в присланном файле.\n\nНужно содержимое страницы "
                "<code>https://chatgpt.com/api/auth/session</code> — там есть поле "
                "<code>accessToken</code>. Пустой ответ <code>{}</code> означает, что "
                "в браузере вы не залогинены.",
            )
            return

        backend = "platform" if token.startswith("sk-") else "chatgpt"
        status = self.api.send(chat_id, "🔍 Проверяю токен и читаю список файлов…")
        message_id = (status or {}).get("message_id")

        client = cleanup.HttpClient(token, timeout=30.0, max_retries=3)
        storage = cleanup.build_storage(backend, client, cleanup.BACKENDS[backend])
        try:
            files = list(storage.list_files())
        except cleanup.ApiError as exc:
            self.report_api_error(chat_id, message_id, backend, exc)
            return

        session = Session(sid=f"{user_id}-{int(time.time())}", token=token, backend=backend, files=files)
        with self.lock:
            old = self.sessions.get(user_id)
            if old:
                old.burn()
            self.sessions[user_id] = session

        text = self.render_summary(session)
        if message_id:
            self.api.edit(chat_id, message_id, text, reply_markup=self.keyboard(session))
        else:
            self.api.send(chat_id, text, reply_markup=self.keyboard(session))

    def report_api_error(
        self, chat_id: int, message_id: Optional[int], backend: str, exc: cleanup.ApiError
    ) -> None:
        if exc.status in (401, 403):
            text = (
                "🔑 Токен не принят (HTTP {}).\n\nТокен сессии chatgpt.com живёт около часа — "
                "обновите страницу <code>/api/auth/session</code> и пришлите свежий файл.\n"
                "Если бот работает с сервера, запросы к chatgpt.com может блокировать "
                "Cloudflare — тогда поможет только ключ платформы <code>sk-...</code>."
            ).format(exc.status)
        else:
            text = f"⚠️ Ошибка API ({backend}):\n<code>{esc(str(exc)[:400])}</code>"
        if message_id:
            self.api.edit(chat_id, message_id, text)
        else:
            self.api.send(chat_id, text)

    def render_summary(self, session: Session) -> str:
        files = session.files
        if not files:
            return "✨ Хранилище уже пустое — удалять нечего."
        total = sum(f.size for f in files)
        lines = [
            f"📦 Аккаунт: <b>{session.backend}</b>",
            f"Найдено файлов: <b>{len(files)}</b> ({cleanup.human_size(total)})",
            "",
        ]
        for item in files[:PREVIEW_LIMIT]:
            lines.append(
                f"• <code>{esc(item.name[:60])}</code> — {cleanup.human_size(item.size)}"
                f", {item.created_text}"
            )
        if len(files) > PREVIEW_LIMIT:
            lines.append(f"… и ещё {len(files) - PREVIEW_LIMIT}")
        lines += ["", "Что делаем? Удаление <b>необратимо</b>."]
        return "\n".join(lines)

    def keyboard(self, session: Session) -> Optional[dict]:
        if not session.files:
            return None
        old30 = sum(1 for f in session.files if (f.age_days or 0) >= 30)
        rows = [[{"text": f"🗑 Удалить все ({len(session.files)})", "callback_data": f"wipe:all:{session.sid}"}]]
        if old30:
            rows.append([{"text": f"🧹 Старше 30 дней ({old30})", "callback_data": f"wipe:30:{session.sid}"}])
        rows.append([{"text": "❌ Отмена", "callback_data": f"cancel::{session.sid}"}])
        return {"inline_keyboard": rows}

    # --- удаление ----------------------------------------------------------

    def on_callback(self, query: dict) -> None:
        message = query.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        message_id = message.get("message_id")
        user_id = (query.get("from") or {}).get("id", 0)
        data = query.get("data", "")
        self.api.answer_callback(query["id"])

        if user_id not in self.allowed or chat_id is None:
            return

        parts = data.split(":")
        action = parts[0]
        scope = parts[1] if len(parts) > 1 else ""
        sid = parts[2] if len(parts) > 2 else ""

        session = self.get_session(user_id)
        if not session or session.sid != sid:
            self.api.edit(chat_id, message_id, "⌛️ Сессия устарела — пришлите файл с токеном заново.")
            return

        if action == "cancel":
            with self.lock:
                self.sessions.pop(user_id, None)
            session.burn()
            self.api.edit(chat_id, message_id, "Отменено. Токен стёрт из памяти.")
            return

        if action != "wipe":
            return

        if session.busy:
            self.api.send(chat_id, "Уже чищу, подождите…")
            return
        session.busy = True
        self.pool.submit(self.run_cleanup, chat_id, message_id, user_id, session, scope)

    def run_cleanup(
        self, chat_id: int, message_id: int, user_id: int, session: Session, scope: str
    ) -> None:
        targets = session.files
        if scope == "30":
            targets = [f for f in targets if (f.age_days or 0) >= 30]
        total = len(targets)
        if not total:
            session.busy = False
            self.api.edit(chat_id, message_id, "Под условие ничего не попало.")
            return

        client = cleanup.HttpClient(session.token, timeout=30.0, max_retries=3)
        storage = cleanup.build_storage(session.backend, client, cleanup.BACKENDS[session.backend])

        state = {"last": 0.0, "errors": 0}
        header = f"🧹 Удаляю {total} файл(ов)…"
        self.api.edit(chat_id, message_id, header + "\n\nудалено 0 из " + str(total))

        def progress(done: int, count: int, record: dict) -> None:
            if record.get("status") == "error":
                state["errors"] += 1
            now = time.time()
            if now - state["last"] < PROGRESS_INTERVAL and done != count:
                return
            state["last"] = now
            bar_len = 12
            filled = int(bar_len * done / count) if count else bar_len
            bar = "█" * filled + "░" * (bar_len - filled)
            tail = f"\nошибок: {state['errors']}" if state["errors"] else ""
            self.api.edit(
                chat_id,
                message_id,
                f"{header}\n\n<code>{bar}</code> {done} из {count}"
                f"\nсейчас: <code>{esc(record.get('name', '')[:40])}</code>{tail}",
            )

        try:
            results = cleanup.delete_files(
                storage,
                targets,
                workers=DELETE_WORKERS,
                delay=DELETE_DELAY,
                quiet=True,
                on_progress=progress,
            )
        except Exception as exc:  # noqa: BLE001
            session.busy = False
            LOG.exception("сбой очистки")
            self.api.edit(chat_id, message_id, f"⚠️ Очистка прервалась: <code>{esc(str(exc)[:300])}</code>")
            return

        deleted = [r for r in results if r["status"] == "deleted"]
        missing = sum(1 for r in results if r["status"] == "already-gone")
        failed = [r for r in results if r["status"] == "error"]
        freed = sum(r.get("size", 0) for r in deleted)

        lines = [
            "✅ <b>Готово</b>",
            f"удалено: <b>{len(deleted)}</b> ({cleanup.human_size(freed)})",
        ]
        if missing:
            lines.append(f"уже отсутствовало: {missing}")
        if failed:
            lines.append(f"ошибок: <b>{len(failed)}</b>")
            for record in failed[:3]:
                lines.append(f"• <code>{esc(record['name'][:40])}</code>: {esc(record.get('error', '')[:120])}")
        lines.append("\n🔒 Токен стёрт из памяти.")
        self.api.edit(chat_id, message_id, "\n".join(lines))

        with self.lock:
            self.sessions.pop(user_id, None)
        session.busy = False
        session.burn()


# --------------------------------------------------------------------------- #
# Запуск
# --------------------------------------------------------------------------- #


def parse_allowed(raw: str) -> set[int]:
    ids: set[int] = set()
    for chunk in re.split(r"[,\s]+", raw or ""):
        if chunk.strip().lstrip("-").isdigit():
            ids.add(int(chunk))
    return ids


def read_setting(name: str, *, file_env: Optional[str] = None) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    path = os.environ.get(file_env or f"{name}_FILE", "").strip()
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    return ""


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    bot_token = read_setting("BOT_TOKEN")
    if not bot_token:
        print("не задан BOT_TOKEN (или BOT_TOKEN_FILE)", file=sys.stderr)
        return 2

    allowed = parse_allowed(os.environ.get("BOT_ALLOWED_USERS", ""))
    if not allowed:
        LOG.warning(
            "BOT_ALLOWED_USERS пуст — бот никого не пустит. "
            "Напишите боту /start, он покажет ваш ID, впишите его в конфиг и перезапустите."
        )

    api = TelegramApi(bot_token)
    bot = CleanupBot(api, allowed)
    try:
        bot.run()
    except KeyboardInterrupt:
        bot.stop()
        print("остановлен", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
