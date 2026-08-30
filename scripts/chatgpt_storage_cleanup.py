#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Массовая очистка файлового хранилища аккаунта OpenAI / ChatGPT.

Поддерживаются два бэкенда:

  platform — официальный Files API (https://api.openai.com/v1/files).
             Токен вида ``sk-...`` (переменная окружения ``OPENAI_API_KEY``).
             Документированный и стабильный вариант.

  chatgpt  — внутренний ``backend-api`` веб-интерфейса chatgpt.com.
             Access token сессии из https://chatgpt.com/api/auth/session
             (переменная окружения ``CHATGPT_ACCESS_TOKEN``).
             API недокументирован: схема ответа и адреса эндпоинтов могут
             измениться в любой момент, а запросы нередко отбивает Cloudflare.

По умолчанию скрипт ничего не удаляет: он показывает список файлов, которые
попали под фильтры. Реальное удаление включается флагом ``--apply``.

Примеры::

    # что будет удалено (ничего не трогаем)
    python chatgpt_storage_cleanup.py --token-file ~/.openai_key

    # удалить всё, что старше 30 дней, без интерактивного подтверждения
    python chatgpt_storage_cleanup.py --apply --yes --older-than-days 30

    # веб-аккаунт chatgpt.com, только файлы с "отчет" в имени
    python chatgpt_storage_cleanup.py --backend chatgpt --apply \
        --name-regex 'отчет' --report cleanup.json

Скрипт использует только стандартную библиотеку.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
PAGE_SIZE = 100

BACKENDS = {
    "platform": "https://api.openai.com/v1",
    "chatgpt": "https://chatgpt.com/backend-api",
}
ENV_TOKENS = {
    "platform": ("OPENAI_API_KEY", "OPENAI_TOKEN"),
    "chatgpt": ("CHATGPT_ACCESS_TOKEN", "OPENAI_SESSION_TOKEN"),
}


class ApiError(RuntimeError):
    """Ошибка обращения к API."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class RemoteFile:
    """Нормализованное описание файла в хранилище."""

    id: str
    name: str
    size: int = 0
    created: Optional[int] = None
    purpose: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def age_days(self) -> Optional[float]:
        if self.created is None:
            return None
        return (time.time() - self.created) / 86400.0

    @property
    def created_text(self) -> str:
        if self.created is None:
            return "?"
        return dt.datetime.fromtimestamp(self.created).strftime("%Y-%m-%d %H:%M")

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "size": self.size,
            "created": self.created,
            "created_text": self.created_text,
            "purpose": self.purpose,
        }


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


class HttpClient:
    """Тонкая обёртка над urllib с ретраями и экспоненциальной паузой."""

    def __init__(
        self,
        token: str,
        *,
        timeout: float = 30.0,
        max_retries: int = 5,
        verbose: bool = False,
    ) -> None:
        self.token = token
        self.timeout = timeout
        self.max_retries = max_retries
        self.verbose = verbose

    def request(
        self,
        method: str,
        url: str,
        *,
        payload: Optional[dict] = None,
        allow_status: Sequence[int] = (),
    ) -> tuple[int, Any]:
        """Выполняет запрос и возвращает ``(status, decoded_body)``.

        Коды из ``allow_status`` не считаются ошибкой и возвращаются наверх.
        """
        body = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            request = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return response.status, _decode(response.read())
            except urllib.error.HTTPError as exc:
                raw = _decode(exc.read())
                if exc.code in allow_status:
                    return exc.code, raw
                if exc.code in RETRY_STATUS and attempt < self.max_retries:
                    self._sleep(attempt, exc.headers.get("Retry-After"))
                    last_error = exc
                    continue
                raise ApiError(f"{method} {url} -> HTTP {exc.code}: {_short(raw)}", exc.code)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < self.max_retries:
                    self._sleep(attempt, None)
                    last_error = exc
                    continue
                raise ApiError(f"{method} {url} -> сеть недоступна: {exc}") from exc

        raise ApiError(f"{method} {url} -> исчерпаны попытки: {last_error}")

    def _sleep(self, attempt: int, retry_after: Optional[str]) -> None:
        delay = 2.0 ** attempt + random.uniform(0, 0.5)
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                pass
        if self.verbose:
            print(f"    повтор через {delay:.1f} c ...", file=sys.stderr)
        time.sleep(delay)


def _decode(raw: bytes) -> Any:
    if not raw:
        return {}
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _short(value: Any, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "..."


# --------------------------------------------------------------------------- #
# Разбор ответов
# --------------------------------------------------------------------------- #


def _pick(data: dict, *keys: str, default: Any = None) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def _parse_ts(value: Any) -> Optional[int]:
    """Приводит время создания к unix-времени (int) или возвращает None."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        # некоторые эндпоинты отдают миллисекунды
        if seconds > 1e12:
            seconds /= 1000.0
        return int(seconds)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return _parse_ts(int(text))
        text = text.replace("Z", "+00:00")
        try:
            return int(dt.datetime.fromisoformat(text).timestamp())
        except ValueError:
            return None
    return None


def parse_file(item: dict) -> Optional[RemoteFile]:
    """Нормализует запись о файле из любого из бэкендов."""
    if not isinstance(item, dict):
        return None
    file_id = _pick(item, "id", "file_id", "fileId")
    if not file_id:
        return None
    size = _pick(item, "bytes", "size", "size_bytes", "file_size", default=0)
    try:
        size = int(size)
    except (TypeError, ValueError):
        size = 0
    return RemoteFile(
        id=str(file_id),
        name=str(_pick(item, "filename", "file_name", "name", "title", default="(без имени)")),
        size=size,
        created=_parse_ts(_pick(item, "created_at", "creation_time", "created", "upload_time")),
        purpose=str(_pick(item, "purpose", "use_case", "kind", default="")),
        raw=item,
    )


def extract_items(payload: Any) -> list[dict]:
    """Достаёт список записей из ответа произвольной формы."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("data", "items", "files", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
        if isinstance(value, dict):
            return extract_items(value)
    return []


# --------------------------------------------------------------------------- #
# Бэкенды
# --------------------------------------------------------------------------- #


class Storage:
    """Общий интерфейс к файловому хранилищу."""

    def __init__(self, client: HttpClient, base_url: str) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")

    def list_files(self) -> Iterator[RemoteFile]:  # pragma: no cover - интерфейс
        raise NotImplementedError

    def delete_file(self, file_id: str) -> str:  # pragma: no cover - интерфейс
        raise NotImplementedError


class PlatformStorage(Storage):
    """Официальный Files API платформы OpenAI."""

    def list_files(self) -> Iterator[RemoteFile]:
        after: Optional[str] = None
        seen: set[str] = set()
        while True:
            query = {"limit": PAGE_SIZE}
            if after:
                query["after"] = after
            _, payload = self.client.request(
                "GET", f"{self.base_url}/files?{urllib.parse.urlencode(query)}"
            )
            items = extract_items(payload)
            if not items:
                return
            for item in items:
                parsed = parse_file(item)
                if parsed and parsed.id not in seen:
                    seen.add(parsed.id)
                    yield parsed
            if isinstance(payload, dict) and not payload.get("has_more"):
                return
            last = parse_file(items[-1])
            if last is None or last.id == after:
                return
            after = last.id

    def delete_file(self, file_id: str) -> str:
        status, payload = self.client.request(
            "DELETE", f"{self.base_url}/files/{urllib.parse.quote(file_id)}", allow_status=(404,)
        )
        if status == 404:
            return "already-gone"
        if isinstance(payload, dict) and payload.get("deleted") is False:
            raise ApiError(f"файл {file_id} не удалён: {_short(payload)}")
        return "deleted"


class ChatGptStorage(Storage):
    """Внутренний backend-api веб-интерфейса chatgpt.com.

    Эндпоинты не документированы, поэтому список файлов читается с пагинацией
    по ``offset``, а удаление пробуется несколькими известными способами:
    ``DELETE /files/{id}``, затем ``POST /files/{id}/delete``.
    """

    DELETE_VARIANTS: tuple[tuple[str, str], ...] = (
        ("DELETE", "{base}/files/{id}"),
        ("POST", "{base}/files/{id}/delete"),
    )

    def __init__(self, client: HttpClient, base_url: str) -> None:
        super().__init__(client, base_url)
        self._variant: Optional[tuple[str, str]] = None
        self._lock = threading.Lock()

    def list_files(self) -> Iterator[RemoteFile]:
        offset = 0
        seen: set[str] = set()
        while True:
            query = urllib.parse.urlencode({"limit": PAGE_SIZE, "offset": offset})
            _, payload = self.client.request("GET", f"{self.base_url}/files?{query}")
            items = extract_items(payload)
            if not items:
                return
            new = 0
            for item in items:
                parsed = parse_file(item)
                if parsed and parsed.id not in seen:
                    seen.add(parsed.id)
                    new += 1
                    yield parsed
            if new == 0 or len(items) < PAGE_SIZE:
                return
            offset += len(items)

    def delete_file(self, file_id: str) -> str:
        quoted = urllib.parse.quote(file_id)
        variants = [self._variant] if self._variant else list(self.DELETE_VARIANTS)
        last_error: Optional[ApiError] = None
        for variant in variants:
            method, template = variant  # type: ignore[misc]
            url = template.format(base=self.base_url, id=quoted)
            try:
                status, _ = self.client.request(
                    method,
                    url,
                    payload={} if method == "POST" else None,
                    allow_status=(404,),
                )
            except ApiError as exc:
                # неподходящий эндпоинт — пробуем следующий вариант
                if exc.status in (400, 405, 422) and self._variant is None:
                    last_error = exc
                    continue
                raise
            if status == 404 and self._variant is None and variant != variants[-1]:
                last_error = ApiError(f"{method} {url} -> HTTP 404", 404)
                continue
            with self._lock:
                self._variant = variant
            return "already-gone" if status == 404 else "deleted"
        raise last_error or ApiError(f"не удалось удалить {file_id}")


def build_storage(backend: str, client: HttpClient, base_url: str) -> Storage:
    return (PlatformStorage if backend == "platform" else ChatGptStorage)(client, base_url)


# --------------------------------------------------------------------------- #
# Фильтры и отчёт
# --------------------------------------------------------------------------- #


def build_filters(args: argparse.Namespace) -> list[Callable[[RemoteFile], bool]]:
    checks: list[Callable[[RemoteFile], bool]] = []
    if args.older_than_days is not None:
        limit = float(args.older_than_days)
        checks.append(lambda f: f.age_days is not None and f.age_days >= limit)
    if args.name_regex:
        pattern = re.compile(args.name_regex, re.IGNORECASE)
        checks.append(lambda f: bool(pattern.search(f.name)))
    if args.exclude_regex:
        pattern = re.compile(args.exclude_regex, re.IGNORECASE)
        checks.append(lambda f: not pattern.search(f.name))
    if args.purpose:
        allowed = {p.lower() for p in args.purpose}
        checks.append(lambda f: f.purpose.lower() in allowed)
    if args.min_size_mb is not None:
        threshold = float(args.min_size_mb) * 1024 * 1024
        checks.append(lambda f: f.size >= threshold)
    return checks


def select_files(
    files: Iterable[RemoteFile],
    checks: Sequence[Callable[[RemoteFile], bool]],
    max_delete: Optional[int] = None,
) -> tuple[list[RemoteFile], int]:
    """Возвращает отобранные файлы и общее число просмотренных."""
    selected: list[RemoteFile] = []
    total = 0
    for item in files:
        total += 1
        if all(check(item) for check in checks):
            selected.append(item)
            if max_delete is not None and len(selected) >= max_delete:
                break
    return selected, total


def human_size(num: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if abs(num) < 1024 or unit == "ГБ":
            return f"{num:.0f} {unit}" if unit == "Б" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} ГБ"


def print_table(files: Sequence[RemoteFile], limit: int = 50) -> None:
    if not files:
        return
    width = min(60, max(len(f.name) for f in files[:limit]))
    print(f"{'ID':<34} {'СОЗДАН':<17} {'РАЗМЕР':>9}  ИМЯ")
    for item in files[:limit]:
        name = item.name if len(item.name) <= width else item.name[: width - 1] + "…"
        print(f"{item.id:<34} {item.created_text:<17} {human_size(item.size):>9}  {name}")
    if len(files) > limit:
        print(f"... и ещё {len(files) - limit} файл(ов)")


# --------------------------------------------------------------------------- #
# Удаление
# --------------------------------------------------------------------------- #


def delete_files(
    storage: Storage,
    files: Sequence[RemoteFile],
    *,
    workers: int = 4,
    delay: float = 0.0,
    verbose: bool = False,
    quiet: bool = False,
    on_progress: Optional[Callable[[int, int, dict], None]] = None,
) -> list[dict]:
    """Удаляет файлы; ``on_progress(done, total, record)`` вызывается после каждого.

    ``quiet=True`` отключает печать в stdout (режим библиотеки).
    """
    results: list[dict] = []
    lock = threading.Lock()
    counter = {"done": 0}

    def worker(item: RemoteFile) -> dict:
        record = item.as_dict()
        try:
            record["status"] = storage.delete_file(item.id)
        except ApiError as exc:
            record["status"] = "error"
            record["error"] = str(exc)
        if delay:
            time.sleep(delay)
        with lock:
            counter["done"] += 1
            position = counter["done"]
        mark = {"deleted": "✓", "already-gone": "·"}.get(record["status"], "✗")
        if not quiet:
            if verbose or record["status"] == "error":
                print(f"  [{position}/{len(files)}] {mark} {item.name} ({item.id})")
                if record.get("error"):
                    print(f"      {record['error']}", file=sys.stderr)
            elif position % 25 == 0 or position == len(files):
                print(f"  удалено {position}/{len(files)}")
        if on_progress is not None:
            try:
                on_progress(position, len(files), record)
            except Exception:  # прогресс не должен ронять удаление
                pass
        return record

    if workers <= 1:
        results = [worker(item) for item in files]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(worker, files))
    return results


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def resolve_token(args: argparse.Namespace) -> str:
    if args.token:
        return args.token.strip()
    if args.token_file:
        path = os.path.expanduser(args.token_file)
        with open(path, "r", encoding="utf-8") as handle:
            token = handle.read().strip()
        if token:
            return token
        raise SystemExit(f"файл с токеном пуст: {path}")
    for name in ENV_TOKENS[args.backend]:
        value = os.environ.get(name)
        if value:
            return value.strip()
    raise SystemExit(
        "токен не найден: передайте --token/--token-file или задайте "
        + " / ".join(ENV_TOKENS[args.backend])
    )


def confirm(count: int, total_size: int) -> bool:
    print(
        f"\nБудет безвозвратно удалено {count} файл(ов) ({human_size(total_size)}).",
        "Введите DELETE для подтверждения: ",
        sep="\n",
        end="",
    )
    try:
        return input().strip() == "DELETE"
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Массовое удаление файлов из хранилища аккаунта OpenAI / ChatGPT.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="По умолчанию работает в режиме предпросмотра, без удаления.",
    )
    parser.add_argument(
        "--backend",
        choices=sorted(BACKENDS),
        default="platform",
        help="platform — api.openai.com (по умолчанию), chatgpt — chatgpt.com/backend-api",
    )
    parser.add_argument("--token", help="токен целиком (не рекомендуется: попадёт в историю)")
    parser.add_argument("--token-file", help="файл, в котором лежит токен")
    parser.add_argument("--base-url", help="переопределить адрес API")

    filters = parser.add_argument_group("фильтры")
    filters.add_argument("--older-than-days", type=float, help="только файлы старше N дней")
    filters.add_argument("--name-regex", help="только файлы, имя которых совпадает с регуляркой")
    filters.add_argument("--exclude-regex", help="пропустить файлы с таким именем")
    filters.add_argument("--purpose", action="append", help="фильтр по purpose (можно повторять)")
    filters.add_argument("--min-size-mb", type=float, help="только файлы не меньше N МБ")
    filters.add_argument("--max-delete", type=int, help="ограничить число удаляемых файлов")

    actions = parser.add_argument_group("выполнение")
    actions.add_argument("--apply", action="store_true", help="действительно удалять файлы")
    actions.add_argument("--yes", action="store_true", help="не спрашивать подтверждение")
    actions.add_argument("--workers", type=int, default=4, help="параллельных удалений (по умолчанию 4)")
    actions.add_argument("--delay", type=float, default=0.0, help="пауза после каждого удаления, с")
    actions.add_argument("--timeout", type=float, default=30.0, help="таймаут запроса, с")
    actions.add_argument("--retries", type=int, default=5, help="число повторов при 429/5xx")
    actions.add_argument("--report", help="сохранить JSON-отчёт в файл")
    actions.add_argument("-v", "--verbose", action="store_true", help="подробный вывод")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    token = resolve_token(args)
    base_url = args.base_url or BACKENDS[args.backend]

    client = HttpClient(
        token, timeout=args.timeout, max_retries=args.retries, verbose=args.verbose
    )
    storage = build_storage(args.backend, client, base_url)

    print(f"Читаю список файлов ({args.backend}: {base_url}) ...")
    try:
        selected, total = select_files(
            storage.list_files(), build_filters(args), args.max_delete
        )
    except ApiError as exc:
        print(f"Ошибка API: {exc}", file=sys.stderr)
        if exc.status in (401, 403):
            print("Похоже, токен истёк или не подходит к выбранному бэкенду.", file=sys.stderr)
        return 2

    total_size = sum(f.size for f in selected)
    stopped = args.max_delete is not None and len(selected) >= args.max_delete
    tail = " — просмотр прерван по --max-delete" if stopped else ""
    print(
        f"Просмотрено файлов: {total}{tail}. "
        f"Под фильтры попало: {len(selected)} ({human_size(total_size)}).\n"
    )
    print_table(selected)

    if not selected:
        print("\nУдалять нечего.")
        return 0

    if not args.apply:
        print("\nРежим предпросмотра. Для удаления добавьте --apply.")
        _write_report(args.report, args, [f.as_dict() | {"status": "dry-run"} for f in selected])
        return 0

    if not args.yes and not confirm(len(selected), total_size):
        print("Отменено.")
        return 1

    print(f"\nУдаляю {len(selected)} файл(ов) ...")
    results = delete_files(
        storage,
        selected,
        workers=max(1, args.workers),
        delay=max(0.0, args.delay),
        verbose=args.verbose,
    )

    deleted = sum(1 for r in results if r["status"] == "deleted")
    missing = sum(1 for r in results if r["status"] == "already-gone")
    failed = [r for r in results if r["status"] == "error"]
    print(f"\nГотово: удалено {deleted}, уже отсутствовало {missing}, ошибок {len(failed)}.")
    for record in failed[:10]:
        print(f"  ✗ {record['name']} ({record['id']}): {record.get('error')}", file=sys.stderr)

    _write_report(args.report, args, results)
    return 1 if failed else 0


def _write_report(path: Optional[str], args: argparse.Namespace, results: Sequence[dict]) -> None:
    if not path:
        return
    report = {
        "backend": args.backend,
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
        "applied": bool(args.apply),
        "count": len(results),
        "files": list(results),
    }
    with open(os.path.expanduser(path), "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    print(f"Отчёт сохранён: {path}")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nПрервано пользователем.", file=sys.stderr)
        sys.exit(130)
