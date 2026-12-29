# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = ["mcp>=2.3,<3"]
# ///
"""MCP-сервер Контур.Эльбы: контрагенты, счета, акты, УПД, ссылки на документы, оплаты.

Запуск как MCP (stdio):  uvx elba-mcp  или  uv run --script elba_mcp.py
Запуск разово из шелла:   elba-mcp list  |  elba-mcp call <инструмент> [args.json | '{...}' | -]

Ключ — ELBA_API_KEY из окружения или из .env рядом со скриптом (при запуске скриптом).
Организация — ELBA_ORG_ID, иначе единственная доступная по ключу.
Журнал счетов — ELBA_STATE_DIR, иначе ~/.local/state/elba-mcp.
Теги шаблонов по умолчанию — ELBA_PLACEHOLDERS, JSON-объект {"Имя тега": "значение"}.
"""

import functools
import http.client
import inspect
import json
import math
import os
import sys
import time
import urllib.error
import uuid
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

try:
    import fcntl
    msvcrt = None
except ImportError:  # Windows
    fcntl = None
    import msvcrt

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictFloat, StrictInt  # pydantic — основа mcp SDK, отдельной зависимостью не объявлен

__version__ = "0.1.6"  # единственное место версии: pyproject.toml читает её отсюда

BASE = "https://elba-api.kontur.ru/v1"
HERE = Path(__file__).resolve().parent
DUP_DAYS = 7  # тот же клиент и та же сумма за неделю — почти наверняка повтор, а не новый счёт

NdsRate = Literal["withoutNds", "nds0", "nds5", "nds10", "nds20", "nds22"]  # nds7 в API Эльбы нет
ProductType = Literal["service", "product"]
BillStatus = Literal["notPaid", "paid", "partiallyPaid", "rejected", "overdue"]
PlaceholderValue = str | StrictInt | StrictFloat  # не int/float: Pydantic превратил бы true в 1


class BillItem(TypedDict):
    __pydantic_config__ = {"extra": "forbid"}  # noqa: RUF012
    name: str
    price: StrictInt | StrictFloat  # не float: Pydantic превратил бы true в 1.0
    quantity: NotRequired[StrictInt | StrictFloat]
    unit: NotRequired[str]
    nds_rate: NotRequired[NdsRate]


class UpdItem(BillItem):
    __pydantic_config__ = {"extra": "forbid"}  # noqa: RUF012
    type: NotRequired[ProductType]


class ElbaError(ToolError):
    """Ожидаемая ошибка: MCP отдаёт её текст клиенту. Прочие исключения SDK скрывает
    за голым «Error executing tool <имя>»."""


def _env(name: str) -> str | None:
    if os.environ.get(name):
        return os.environ[name]
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            k, sep, v = line.partition("=")
            if sep and k.strip() == name:
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                return v
    return None


STATE = Path(_env("ELBA_STATE_DIR") or Path.home() / ".local/state/elba-mcp")


def _request(method: str, path: str, body: dict | None = None, query: dict | None = None,
             accept: tuple[int, ...] = ()):
    """accept — HTTP-коды ошибок, которые вызывающий разбирает сам: они возвращаются, а не бросаются."""
    key = (_env("ELBA_API_KEY") or "").strip()
    if not key:
        raise ElbaError(f"нет ELBA_API_KEY ни в окружении, ни в {HERE / '.env'}")
    if not all(33 <= ord(c) < 127 for c in key):
        # urllib вывел бы значение заголовка, то есть ключ, в текст ошибки
        raise ElbaError("ELBA_API_KEY содержит пробелы, переводы строк или не-ASCII символы — проверьте ключ")
    url = BASE + path
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    # POST без тела — с пустым телом: без Content-Length часть серверов отвечает 411
    data = json.dumps(body).encode() if body is not None else (None if method == "GET" else b"")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-Kontur-ApiKey", key)
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")[:1000]
        if e.code in accept:
            try:
                return e.code, json.loads(text) if text else None
            except ValueError:
                return e.code, text
        raise ElbaError(f"{method} {path}: HTTP {e.code} {text}") from None
    except (OSError, ValueError, http.client.HTTPException) as e:  # сеть, тайм-аут, обрыв, не-JSON
        hint = "" if method == "GET" else " — документ мог создаться, проверьте в Эльбе перед повтором"
        raise ElbaError(f"{method} {path}: {type(e).__name__} {e}{hint}") from None


@functools.cache  # ошибки не кэшируются, удачный ответ — на весь процесс
def _org() -> str:
    org = _env("ELBA_ORG_ID")
    if org:
        return org
    _, res = _request("GET", "/organizations", query={"offset": 0, "limit": 100})
    orgs = res["organizations"]
    if len(orgs) != 1:
        raise ElbaError(f"организаций по ключу {len(orgs)}, задайте ELBA_ORG_ID: {orgs}")
    return orgs[0]["id"]


def _wait_task(task: dict, timeout: float = 30) -> dict:
    """Поиск отвечает 200 сразу или 202 с асинхронной операцией — ждём её результат."""
    deadline = time.monotonic() + timeout
    while True:
        _, st = _request("GET", f"/long-running-tasks/{task['id']}")
        if st["status"] == "completed":
            return st["result"]
        if st["status"] == "failed":
            raise ElbaError(f"операция {task['id']} не выполнена: {st.get('errorDescription')}")
        if time.monotonic() > deadline:
            raise ElbaError(f"операция {task['id']} не завершилась за {timeout} с")
        time.sleep(1)


_NDS_PCT = {"nds0": 0, "nds5": 5, "nds10": 10, "nds18": 18, "nds20": 20, "nds22": 22}


def _payable(rows: list[dict], with_nds: bool | None, sums_with_nds: bool | None) -> float:
    """Сумма к оплате по позициям (price, quantity, ndsRate): при «НДС сверху» — с НДС, чтобы 100 + 20% и
    120 «в том числе» считались для дублей одной суммой."""
    top = with_nds and not sums_with_nds
    total = sum(Decimal(str(r["price"])) * Decimal(str(r["quantity"]))
                * (1 + Decimal(_NDS_PCT.get(r.get("ndsRate"), 0) if top else 0) / 100) for r in rows)
    return float(Decimal(total).quantize(Decimal("0.01"), ROUND_HALF_UP))  # Decimal: 10.675 → 10.68 при любом пути


def _sums_with_nds(with_nds: bool, sums_with_nds: bool | None) -> bool | None:
    """sumsWithNDS для Эльбы: цена позиции уже включает НДС. Без with_nds — ошибка, а не тихий счёт без НДС."""
    if sums_with_nds and not with_nds:
        raise ElbaError("sums_with_nds=true без with_nds=true — включите with_nds или уберите sums_with_nds")
    return sums_with_nds if with_nds else None


def _iso_date(value: str | None, label: str) -> str | None:
    """Дата ГГГГ-ММ-ДД или None. Проверяется до запроса: иначе Эльба ответит 400, а ValueError из проверки
    дублей дошёл бы до клиента с ложным «документ мог создаться»."""
    if value is None:
        return None
    v = value.strip() if isinstance(value, str) else value
    try:
        if not isinstance(v, str) or len(v) != 10:
            raise ValueError
        date.fromisoformat(v)
    except ValueError:
        raise ElbaError(f"{label}: дата должна быть в формате ГГГГ-ММ-ДД, например {date.today().isoformat()}, "
                        f"а не {value!r}") from None
    return v


def _reason(name: str | None, number: str | None, when: str | None) -> tuple[str | None, str | None, str | None]:
    """Основание документа: без названия Эльба требует reasonDate null (HTTP 400)."""
    name = (name or "").strip() or None
    number = (number or "").strip() or None
    when = _iso_date(when, "reason_date")
    if (number or when) and not name:
        raise ElbaError("reason_number и reason_date задаются вместе с reason_name (например «Счёт»)")
    return name, number, when


def _open_accounts(org: str) -> list[dict]:
    """Открытые банковские счета организации, все страницы."""
    out, offset, limit = [], 0, 100
    while True:
        page = _request("GET", f"/organizations/{org}/bank-accounts", query={"offset": offset, "limit": limit})[1]["bankAccounts"]
        out += [a for a in page if not a["closed"]]
        if len(page) < limit:
            return out
        offset += limit


def _bank_account(org: str, given: str | None) -> str | None:
    """Явно заданный или единственный открытый счёт. Без открытых — None, решает Эльба;
    при нескольких — ошибка: молча подставленный основной может оказаться не тем, куда ждут оплату."""
    if given:
        return given
    opened = _open_accounts(org)
    if len(opened) > 1:
        raise ElbaError(f"открытых банковских счетов {len(opened)}, укажите bank_account_id: {opened}")
    return opened[0]["id"] if opened else None


_BILL_ITEM_KEYS = {"name", "price", "quantity", "unit", "nds_rate"}
_UPD_ITEM_KEYS = _BILL_ITEM_KEYS | {"type"}


def _valid_rate(rate: object, label: str) -> str:
    if not isinstance(rate, str) or not rate.strip():
        raise ElbaError(f"{label}: nds_rate должна быть непустой строкой (например nds5, nds20, nds22)")
    return rate.strip()


def _items(items: list[dict], with_nds: bool = False, nds_rate: str | None = None, upd: bool = False) -> list[dict]:
    """Валидация и преобразование позиций для счёта, акта и УПД.
    При with_nds=True ставка обязательна (общая nds_rate или у каждой позиции) — сама не подставляется."""
    if not items:
        raise ElbaError("нужна хотя бы одна позиция в items")
    common_rate = _valid_rate(nds_rate, "документ") if nds_rate is not None else None
    if not with_nds and common_rate and common_rate != "withoutNds":
        raise ElbaError("nds_rate указана при with_nds=false — включите with_nds=true или уберите nds_rate")
    allowed = _UPD_ITEM_KEYS if upd else _BILL_ITEM_KEYS
    out = []
    for i, it in enumerate(items, 1):
        if not isinstance(it, dict):
            raise ElbaError(f"позиция {i}: ожидается объект с полями name и price")
        unknown = set(it) - allowed
        if unknown:
            raise ElbaError(f"позиция {i}: неизвестные поля {', '.join(sorted(unknown))}")
        name = it.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ElbaError(f"позиция {i}: нужно непустое name")
        price = it.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
            raise ElbaError(f"позиция {i}: price должна быть конечным числом больше 0")
        qty = it.get("quantity", 1)
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not math.isfinite(qty) or qty <= 0:
            raise ElbaError(f"позиция {i}: quantity должно быть конечным числом больше 0")
        unit = "усл." if it.get("unit") is None else it["unit"]
        if not isinstance(unit, str) or not unit.strip():
            raise ElbaError(f"позиция {i}: unit должна быть непустой строкой")
        item_rate = _valid_rate(it["nds_rate"], f"позиция {i}") if "nds_rate" in it and it["nds_rate"] is not None else None
        if not with_nds and item_rate and item_rate != "withoutNds":
            raise ElbaError(f"позиция {i}: nds_rate указана при with_nds=false — включите with_nds=true или уберите nds_rate")
        row = {
            "productName": name,
            "unitName": unit,
            "quantity": qty,
            "price": price,
        }
        if with_nds:
            rate = item_rate if item_rate is not None else common_rate
            if rate is None:
                raise ElbaError(f"позиция {i}: для документа с НДС укажите nds_rate (общий или у позиции)")
            row["ndsRate"] = rate
        if upd:
            ptype = it.get("type", "service")
            if ptype not in ("service", "product"):
                raise ElbaError(f"позиция {i}: type должен быть 'service' или 'product'")
            row["productType"] = ptype
        out.append(row)
    return out


def _valid_placeholder_value(name: str, val: object) -> str:
    if isinstance(val, bool) or val is None:
        raise ElbaError(f"тег «{name}»: значение должно быть строкой или числом")
    if isinstance(val, (int, float)):
        if not math.isfinite(val):
            raise ElbaError(f"тег «{name}»: значение должно быть конечным числом")
        return str(val)
    if not isinstance(val, str) or not val.strip():
        raise ElbaError(f"тег «{name}»: значение должно быть непустой строкой или числом")
    return val.strip()


def _default_placeholders() -> dict[str, str]:
    raw = (_env("ELBA_PLACEHOLDERS") or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise ElbaError(f"ELBA_PLACEHOLDERS: некорректный JSON ({e})") from None
    if not isinstance(data, dict):
        raise ElbaError("ELBA_PLACEHOLDERS: ожидается JSON-объект {имя_тега: значение}")
    out = {}
    for k, v in data.items():
        if not isinstance(k, str) or not k.strip():
            raise ElbaError("ELBA_PLACEHOLDERS: имена тегов должны быть непустыми строками")
        out[k] = _valid_placeholder_value(k, v)
    return out


def _resolve_placeholders(
    org: str,
    template_id: str | None,
    placeholders: dict[str, PlaceholderValue] | None,
    inherited: list[dict] | None = None,
    doc_type: str | None = None,
) -> list[dict] | None:
    """Собрать и проверить placeholderItems для шаблона.
    Приоритет: явно переданные placeholders → унаследованные (elba_repeat_bill) → ELBA_PLACEHOLDERS.
    Лишний или незаполненный тег шаблона — ошибка до создания документа."""
    if placeholders is not None and not isinstance(placeholders, dict):
        raise ElbaError("placeholders должен быть объектом {имя_тега: значение}")
    given = placeholders or {}
    if not template_id:
        if given:
            raise ElbaError("переданы placeholders, но не указан template_id")
        return None
    # Теги — из списка шаблонов: GET document-templates/{id} на системный шаблон «Счёт» отвечает 404,
    # хотя список его отдаёт и Эльба сама ставит его в счета.
    tpl = next((t for t in _templates(org) if t.get("id") == template_id), None)
    if tpl is None:
        raise ElbaError(f"шаблона {template_id} нет в списке шаблонов организации (elba_templates)")
    if doc_type and tpl.get("documentType") and tpl["documentType"] != doc_type:
        raise ElbaError(f"шаблон {template_id} «{tpl.get('name')}» — для документов {tpl['documentType']}, а не {doc_type}")
    tpl_tags = list(dict.fromkeys(p["name"] for p in (tpl.get("placeholders") or []) if p.get("name")))
    tpl_set = set(tpl_tags)
    extra = [k for k in given if k not in tpl_set]
    if extra:
        available = ", ".join(tpl_tags) if tpl_tags else "нет"
        raise ElbaError(f"тегов {extra} нет в шаблоне {template_id} (теги шаблона: {available})")
    if not tpl_tags:
        return None
    inherited_map = {}
    for p in inherited or []:
        val = p.get("value")
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if p.get("name") in tpl_set:
            inherited_map[p["name"]] = val
        elif p.get("formatName") in tpl_set:
            inherited_map[p["formatName"]] = val
    defaults = _default_placeholders()
    resolved, missing = [], []
    for name in tpl_tags:
        if name in given:
            raw_val = given[name]
        elif name in inherited_map:
            raw_val = inherited_map[name]
        elif name in defaults:
            raw_val = defaults[name]
        else:
            missing.append(name)
            continue
        resolved.append({"name": name, "value": _valid_placeholder_value(name, raw_val)})
    if missing:
        raise ElbaError(f"не заполнены теги шаблона {template_id}: {missing}. "
                        "Передайте их в placeholders или задайте в ELBA_PLACEHOLDERS")
    return resolved


def _templates(org: str):
    """Шаблоны организации, постранично и лениво: поиск по id не ждёт следующих страниц."""
    offset, limit = 0, 100
    while True:
        res = _request("GET", f"/organizations/{org}/document-templates",
                       query={"offset": offset, "limit": limit})[1]
        page = res.get("documentTemplates") if isinstance(res, dict) else None
        if not isinstance(page, list):
            raise ElbaError(f"неожиданный ответ Эльбы на список шаблонов: {str(res)[:300]}")
        yield from page
        if len(page) < limit:
            return
        offset += limit


def _ensure_state_dir() -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            STATE.chmod(0o700)
        except OSError:
            pass


@contextmanager
def _locked(name: str, shared: bool = False):
    """Блокировка между процессами: сервер запущен в каждой сессии Claude, и работают они параллельно."""
    if not fcntl and not msvcrt:  # без блокировки две сессии создадут два одинаковых документа — лучше отказ
        raise ElbaError("нет ни fcntl, ни msvcrt: журнал и защита от дублей без блокировки не поддерживаются")
    _ensure_state_dir()
    with open(STATE / name, "a+") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
            return
        _win_lock(lock)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _win_lock(lock, timeout: float = 300) -> None:
    """msvcrt.LK_LOCK ждёт всего 10 с, а операция с несколькими запросами к API бывает дольше — ждём сами."""
    deadline = time.monotonic() + timeout
    while True:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() > deadline:
                raise ElbaError(f"журнал занят другой сессией дольше {timeout:.0f} с") from None
            time.sleep(0.1)


def _exclusive():
    """Проверка дублей, создание документа и запись в журнал — одной операцией: иначе две сессии
    одновременно пройдут проверку и создадут два документа. Так же опрос ленты оплат — иначе откат курсора."""
    return _locked("operation.lock")


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    raw = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())  # иначе при сбое питания после replace журнал может оказаться пустым
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@contextmanager
def _journal(write: bool = True):
    """Журнал счетов организации. Ведётся здесь, потому что API Эльбы не отдаёт список счетов — только по id.
    write=False — только чтение под разделяемой блокировкой без перезаписи файла."""
    path = STATE / f"journal-{_org()}.json"
    with _locked("journal.lock", shared=not write):
        # кодировка явно: на Windows по умолчанию cp1252, и русское имя клиента уронило бы запись
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError as e:
            raise ElbaError(f"журнал {path} повреждён ({e}) — восстановите его из резервной копии") from None
        if not isinstance(data, dict) or not isinstance(data.setdefault("bills", {}), dict):
            raise ElbaError(f"журнал {path} повреждён: ожидается объект с полем bills")
        data.setdefault("news_offset", None)
        yield data
        if write:
            _write_json(path, data)


def _contractor_name(contractor_id: str | None) -> str | None:
    if not contractor_id:
        return None
    try:
        c = _request("GET", f"/organizations/{_org()}/contractors/{contractor_id}")[1]
        return c.get("shortName") or c.get("name")
    except ElbaError:
        return None


def _total(bill: dict) -> float | None:
    """Сумма счёта по позициям; None, если Эльба не вернула сумму хоть одной."""
    sums = [i.get("sum") for i in bill.get("warehouseItems") or []]
    return sum(sums) if sums and None not in sums else None


def _apply_bill_entry(j: dict, bill: dict, cname: str | None = None,
                      project: str | None = None, extra: dict | None = None) -> dict:
    """Обновить одну запись счёта в уже открытом журнале (без сетевых вызовов под блокировкой)."""
    fields = {k: bill.get(k) for k in ("number", "contractorId", "status")}
    fields["date"] = (bill.get("date") or "")[:10] or None
    fields["project"] = project
    if extra:
        fields.update(extra)
    entry = j["bills"].setdefault(bill["id"], {})
    for kind in ("act", "upd"):
        if fields.get(kind) and fields[kind] != entry.get(kind):
            # новый акт или УПД: ссылка прежнего документа ему не принадлежит, иначе
            # elba_link_publish по новому документу снял бы ссылку старого
            for k in _link_keys(kind):
                entry.pop(k, None)
    cid = fields["contractorId"]
    if cid and (cid != entry.get("contractorId") or "contractor" not in entry):
        entry.pop("contractor", None)  # имя прежнего клиента хуже, чем никакого
        if cname:
            fields["contractor"] = cname
    entry.update({k: v for k, v in fields.items() if v is not None})
    if "warehouseItems" in bill:
        entry["total"] = _total(bill)
        rows = bill["warehouseItems"] or []
        # requested — к оплате, как при создании: по нему ловятся дубли
        discount = bill.get("withDiscount") or any(r.get("discount") for r in rows)
        # со скидкой _payable дал бы сумму без неё — дубль сверяется с total из Эльбы
        if rows and not discount and all(r.get("price") is not None and r.get("quantity") is not None for r in rows):
            entry["requested"] = _payable(rows, bill.get("withNDS"), bill.get("sumsWithNds"))
            entry["requestedPayable"] = True  # до 0.1.3 requested хранил сумму без НДС сверху
        elif not (extra and "requested" in extra):  # при создании сумма известна из запроса — оставить её
            entry.pop("requested", None)
            entry.pop("requestedPayable", None)  # иначе дубль сверялся бы с total только как с суммой к оплате
    return {"id": bill["id"], **entry}


def _track(bill: dict, project: str | None = None, only_existing: bool = False, **extra) -> dict | None:
    """Записать или обновить счёт в журнале. Пустые поля не затирают известное — кроме сумм:
    у перечитанного счёта (с позициями) они всегда свежие, даже неизвестные.
    only_existing — только обновить: наличие проверяется под той же блокировкой, что и запись, иначе
    параллельный elba_untrack_bill вернулся бы из старого ответа. Убранный elba_untrack_bill счёт
    возвращается с прежней записью: без неё пропали бы акт и УПД и защита от второго."""
    cid = bill.get("contractorId")
    cname = None
    with _journal(write=False) as j:
        cur = j["bills"].get(bill["id"])
    if cur is None and only_existing:
        return None  # без лишнего запроса имени клиента; под блокировкой записи проверяется ещё раз
    if cid:
        if cur is None or cid != cur.get("contractorId") or "contractor" not in cur:
            cname = _contractor_name(cid)  # сетевой запрос — строго вне journal.lock
    with _journal() as j:
        if bill["id"] not in j["bills"]:
            if only_existing:
                return None
            old = (j.get("untracked") or {}).pop(bill["id"], None)
            if isinstance(old, dict):
                for prefix in ("", "act", "upd"):  # пока счёт был вне журнала, ссылку могли снять
                    k_pub = _link_keys(prefix)[2]
                    if k_pub in old:
                        old[k_pub] = None
                j["bills"][bill["id"]] = old
        return _apply_bill_entry(j, bill, cname=cname, project=project, extra=extra)


def _tracked(bill_id: str) -> dict | None:
    with _journal(write=False) as j:
        entry = j["bills"].get(bill_id)
        return dict(entry) if entry is not None else None


def _fetch_bill(bill_id: str) -> dict:
    bill = _request("GET", f"/organizations/{_org()}/bills/{bill_id}")[1]
    bill["total"] = _total(bill)
    if bill["total"] is None:
        bill["totalWarning"] = "Эльба не вернула суммы позиций — итог неизвестен, сверьте счёт по ссылке"
    if bill.get("placeholderItems"):
        bill["placeholders"] = {
            p.get("formatName") or p.get("name"): p.get("value")
            for p in bill["placeholderItems"]
            if isinstance(p, dict) and (p.get("formatName") or p.get("name"))
        }
        named = [p.get("formatName") or p.get("name") for p in bill["placeholderItems"] if isinstance(p, dict)]
        warn = []
        if len([n for n in named if n]) < len(bill["placeholderItems"]):
            warn.append("Эльба вернула теги без имени")
        if len(set(filter(None, named))) < len(list(filter(None, named))):
            warn.append("у нескольких тегов одно имя — в placeholders только последний")
        if warn:
            bill["placeholdersWarning"] = "; ".join(warn) + " — сверьте теги счёта по ссылке"
    return bill


def _refresh_bills(ids: list[str], existing: dict[str, dict]) -> tuple[dict[str, dict], list[dict]]:
    """Параллельно перечитать пачку счетов и обновить журнал одной записью (без сети под блокировкой)."""
    if not ids:
        return {}, []
    fresh, errors = {}, []
    if len(ids) == 1:
        try:
            fresh[ids[0]] = _fetch_bill(ids[0])
        except ElbaError as e:
            errors.append({"id": ids[0], "error": str(e)})
    else:
        def fetch(bid: str):
            try:
                return bid, _fetch_bill(bid), None
            except ElbaError as e:
                return bid, None, str(e)

        with ThreadPoolExecutor(max_workers=min(4, len(ids))) as pool:
            for bid, bill, err in pool.map(fetch, ids):
                if err is not None:
                    errors.append({"id": bid, "error": err})
                else:
                    fresh[bid] = bill
    if fresh:
        need_cids = {
            b["contractorId"] for bid, b in fresh.items()
            if b.get("contractorId")
            and (b["contractorId"] != existing.get(bid, {}).get("contractorId")
                 or "contractor" not in existing.get(bid, {}))
        }
        cnames = {cid: _contractor_name(cid) for cid in need_cids}
        try:
            with _journal() as j:
                for bid, bill in fresh.items():
                    if bid in j["bills"]:
                        _apply_bill_entry(j, bill, cname=cnames.get(bill.get("contractorId")))
        except Exception:
            pass  # журнал — вспомогательный: его сбой не должен скрыть свежие счета
    return fresh, errors


def _news(org: str, offset: int) -> list[dict]:
    news = []
    while True:
        _, res = _request("GET", f"/organizations/{org}/document-news", query={"offset": offset, "limit": 1000})
        batch = res["news"]
        news += batch
        if len(batch) < 1000:
            # по возрастанию id: последняя новость о счёте — его текущая сумма, порядок ответа не гарантирован
            return sorted(news, key=lambda n: n["id"])
        offset = max(n["id"] for n in batch) + 1  # offset — id новости, с которой читать


def _latest_payments(org: str) -> dict:
    """Последняя новость об оплате по каждому счёту — его текущая оплаченная сумма.
    Инкрементально кэшируется в журнале (payments_offset), чтобы не выкачивать всю ленту с 0 каждый раз."""
    cached, start_offset = {}, 0
    try:
        with _journal(write=False) as j:
            # кэш до 0.1.5 мог взять не последнюю новость (без сортировки по id) — читаем ленту заново
            if (isinstance(j.get("payments"), dict) and isinstance(j.get("payments_offset"), int)
                    and j.get("paymentsSorted")):
                cached = dict(j["payments"])
                start_offset = j["payments_offset"]
    except Exception:
        pass
    news = _news(org, start_offset)
    if not news:
        return cached
    updates = {n["newsContent"]["billId"]: n["newsContent"]
               for n in news if n.get("newsType") == "billPaymentNews"}
    cached.update(updates)
    new_offset = max(n["id"] for n in news) + 1
    try:
        with _journal() as j:
            cur_offset = j.get("payments_offset") if isinstance(j.get("payments_offset"), int) else 0
            rebuild = start_offset == 0 and not j.get("paymentsSorted")
            if rebuild:  # полный срез с 0 заменяет старый кэш целиком
                j["payments"], j["payments_offset"], j["paymentsSorted"] = updates, new_offset, True
            # пишем только при монотонном росте, когда наш срез перекрывает cur_offset целиком
            elif start_offset <= cur_offset < new_offset:
                saved = j.get("payments") if isinstance(j.get("payments"), dict) else {}
                saved.update(updates)
                j["payments"] = saved
                j["payments_offset"] = new_offset
    except Exception:
        pass
    return cached


def _paid(entry: dict, latest: dict) -> float | None:
    """Оплаченная часть счёта из журнала: None — узнать нельзя."""
    status = entry.get("status")
    if status == "paid":  # переплата видна по ленте; устаревшая частичная новость меньше суммы счёта
        total, rel = entry.get("total"), latest.get(entry["id"], {}).get("relatedPaymentsSum")
        return rel if total is None else (total if rel is None else max(total, rel))
    if status == "notPaid":
        return 0
    if entry["id"] in latest:
        return latest[entry["id"]]["relatedPaymentsSum"]
    # оплат по счёту в ленте не было: просрочен без оплат — 0, частичная оплата без новости — неизвестно
    return 0 if status == "overdue" else None


def _merge_fresh(entry: dict, bill: dict) -> None:
    """Реквизиты строки — из свежего ответа: запись журнала в elba_get_bill могла не пройти."""
    if bill.get("contractorId") != entry.get("contractorId"):
        entry.pop("contractor", None)
    entry.update(number=bill.get("number"), date=(bill.get("date") or "")[:10] or None,
                 contractorId=bill.get("contractorId"), total=bill["total"], status=bill.get("status"))


def _sum(values: list) -> float | None:
    return round(sum(values), 2) if all(v is not None for v in values) else None


_INSTRUCTIONS = (
    "Контур.Эльба: через сервер выставляются настоящие финансовые документы клиентам.\n"
    "- Перед elba_create_contractor проверьте клиента по ИНН (elba_find_contractor); реквизиты по ИНН — elba_lookup_inn.\n"
    "- Email и телефон клиента — в elba_get_contractor: elba_find_contractor контактов не отдаёт.\n"
    "- Счёт по номеру — elba_get_bill(\"<номер>\") (ищет в журнале). Менять счёт API не умеет: webEditUrl из elba_get_bill — "
    "редактор в Эльбе для владельца, не для клиента; после правки — снова elba_get_bill.\n"
    "- До создания счёта, акта или УПД покажите пользователю клиента, позиции, сумму, НДС (ставка; в том числе или сверху цены), дату, шаблон и значения тегов шаблона и дождитесь подтверждения.\n"
    "- При with_nds=true всегда явно указывайте nds_rate (общий или у каждой позиции).\n"
    "- Письма клиентам со ссылками создавайте только черновиками — не отправляйте сами."
)
_READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
_UPDATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
_CREATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)


def _tool(annotations: ToolAnnotations, hint: str | None = None):
    """@mcp.tool, но непредвиденное исключение (KeyError на неожиданном ответе Эльбы и т. п.) доходит
    до клиента текстом: SDK показывает текст только у ToolError (ElbaError), прочие — «Error executing tool».
    Возвращает исходную функцию: прямые вызовы (CLI, тесты) видят исключения как есть.
    hint — что проверить после сбоя; у создающих по умолчанию — не создался ли документ."""
    if hint is None and not annotations.read_only_hint:
        hint = "документ мог создаться, проверьте в Эльбе перед повтором"
    suffix = f" — {hint}" if hint else ""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except ElbaError:
                raise
            except Exception as e:
                raise ElbaError(f"неожиданный ответ или сбой: {type(e).__name__}: {e}{suffix}") from e
        mcp.tool(annotations=annotations)(wrapper)
        return fn
    return deco

mcp = MCPServer("elba", version=__version__, instructions=_INSTRUCTIONS)


@_tool(_READ)
def elba_organizations() -> dict:
    """Организации, доступные по ключу, и их банковские счета."""
    _, res = _request("GET", "/organizations", query={"offset": 0, "limit": 100})
    for o in res["organizations"]:
        _, acc = _request("GET", f"/organizations/{o['id']}/bank-accounts", query={"offset": 0, "limit": 100})
        o["bankAccounts"] = acc["bankAccounts"]
    return res


@_tool(_READ)
def elba_templates() -> list[dict]:
    """Шаблоны документов (счета, акты, договоры) и их теги (placeholders) — id для template_id в счетах и актах.
    У тега, заданного в ELBA_PLACEHOLDERS, есть "default" — значение, которое подставится, если тег не передать."""
    templates = list(_templates(_org()))
    # ELBA_PLACEHOLDERS читается, только если есть теги: опечатка в нём не мешает выбрать шаблон без тегов
    defaults = _default_placeholders() if any(t.get("placeholders") for t in templates) else {}
    for t in templates:
        for p in t.get("placeholders") or []:
            if isinstance(p, dict) and p.get("name") in defaults:
                p["default"] = defaults[p["name"]]
    return templates


@_tool(_READ)
def elba_find_contractor(inn: str | None = None, name: str | None = None, kpp: str | None = None) -> list[dict]:
    """Найти контрагента в Эльбе по ИНН (надёжнее) и/или названию.
    Контактов (email, телефон) поиск не отдаёт — они в elba_get_contractor по id."""
    flt = {k: v.strip() for k, v in {"inn": inn, "name": name, "kpp": kpp}.items() if v and v.strip()}
    if not flt:
        raise ElbaError("укажите inn или name")
    code, res = _request("POST", f"/organizations/{_org()}/contractors/search", {"filter": flt, "limit": 50})
    if code == 202:
        res = _wait_task(res)
    return res["contractors"]


@_tool(_READ)
def elba_get_contractor(contractor_id: str) -> dict:
    """Карточка контрагента с контактами."""
    return _request("GET", f"/organizations/{_org()}/contractors/{contractor_id}")[1]


@_tool(_CREATE)
def elba_create_contractor(
    name: str,
    inn: str | None = None,
    kpp: str | None = None,
    short_name: str | None = None,
    address: str | None = None,
    ogrn: str | None = None,
    contact_name: str | None = None,
    contact_email: str | None = None,
    contact_phone: str | None = None,
    allow_duplicate: bool = False,
) -> dict:
    """Создать контрагента. Если указан inn, проверяет дубль в Эльбе (по ИНН и КПП, если задан);
    allow_duplicate=true — создать всё равно."""
    def clean(v: str | None) -> str | None:
        return (v or "").strip() or None  # пробельное поле ушло бы в Эльбу (email «   » — HTTP 400)

    name = clean(name)
    if not name:
        raise ElbaError("нужно непустое name — полное название клиента")
    inn, kpp, short_name, address, ogrn = clean(inn), clean(kpp), clean(short_name), clean(address), clean(ogrn)
    contact_name, contact_email, contact_phone = clean(contact_name), clean(contact_email), clean(contact_phone)
    body = {"name": name, "inn": inn, "kpp": kpp, "shortName": short_name, "address": address, "ogrn": ogrn}
    if contact_name or contact_email or contact_phone:
        body["contacts"] = [{
            "name": contact_name,
            "phone": contact_phone,
            "emails": [contact_email] if contact_email else [],
        }]
    payload = {k: v for k, v in body.items() if v is not None}
    with _exclusive():
        if inn and not allow_duplicate:
            found = elba_find_contractor(inn=inn)
            dups = [
                {"id": c.get("id"), "name": c.get("shortName") or c.get("name"),
                 "inn": c.get("inn"), "kpp": c.get("kpp")}
                for c in found
                if (c.get("inn") or "").strip() == inn
                and (not kpp or not (c.get("kpp") or "").strip() or (c.get("kpp") or "").strip() == kpp)
            ]
            if dups:
                raise ElbaError(f"контрагент с ИНН {inn} уже есть в Эльбе: {dups}. "
                                "Если нужен дубль — allow_duplicate=true")
        return _request("POST", f"/organizations/{_org()}/contractors", payload)[1]


@_tool(_CREATE)
def elba_create_bill(
    contractor_id: str,
    items: list[BillItem],
    bill_date: str | None = None,
    number: str | None = None,
    comment: str | None = None,
    with_nds: bool = False,
    nds_rate: NdsRate | None = None,
    bank_account_id: str | None = None,
    template_id: str | None = None,
    placeholders: dict[str, PlaceholderValue] | None = None,
    project: str | None = None,
    allow_duplicate: bool = False,
    sums_with_nds: bool = False,
) -> dict:
    """Выставить счёт клиенту.

    items — список {"name": "Название услуги", "price": 10000, "quantity": 1, "unit": "усл."};
    quantity и unit необязательны (1 и «усл.»).
    with_nds — счёт с НДС; при with_nds=true укажите общий nds_rate (withoutNds, nds0, nds5, nds10,
    nds20, nds22) или "nds_rate" у каждой позиции — ставка сама не подставляется.
    sums_with_nds — цена уже включает НДС («в том числе»); по умолчанию false: НДС начисляется сверху цены.
    bill_date — ГГГГ-ММ-ДД, по умолчанию сегодня; number — по умолчанию следующий номер Эльбы.
    template_id — шаблон из elba_templates; сверьте его текст: шаблон-оферта может описывать не тот договор.
    placeholders — словарь {имя_тега: значение} для пользовательских тегов шаблона; значения по умолчанию
    берутся из ELBA_PLACEHOLDERS (JSON). Незаполненный или лишний тег шаблона — ошибка, счёт не создаётся.
    bank_account_id — по умолчанию единственный открытый счёт организации; при нескольких открытых обязателен.
    project — метка для журнала (например сайт клиента), по ней видно, за что счёт.
    Счёт записывается в журнал. Если тому же клиенту на ту же сумму счёт выставлен в пределах недели,
    создание останавливается; allow_duplicate=true — выставить всё равно.
    Возвращает счёт с номером, суммой и статусом.
    """
    with _exclusive():
        return _create_bill(contractor_id, items, bill_date, number, comment, with_nds, nds_rate,
                            bank_account_id, template_id, placeholders, project, allow_duplicate,
                            sums_with_nds=sums_with_nds)


def _create_bill(contractor_id, items, bill_date, number, comment, with_nds, nds_rate,
                 bank_account_id, template_id, placeholders, project, allow_duplicate,
                 inherited_placeholders: list[dict] | None = None, sums_with_nds: bool | None = None) -> dict:
    org = _org()
    bill_date = _iso_date(bill_date, "bill_date") or date.today().isoformat()
    template_id = (template_id or "").strip() or None
    sums = _sums_with_nds(with_nds, sums_with_nds)
    rows = _items(items, with_nds=with_nds, nds_rate=nds_rate)
    requested = _payable(rows, with_nds, sums)
    # до 0.1.3 requested = round(float price × quantity) — без НДС сверху и с округлением float
    legacy = (_payable(rows, False, None), round(sum(float(r["price"]) * float(r["quantity"]) for r in rows), 2))
    if not allow_duplicate:
        with _journal(write=False) as j:
            dups = [
                {"id": bid, **e} for bid, e in j["bills"].items()
                if e.get("contractorId") == contractor_id
                # старые записи: совпадение с любой из сумм — лишний вопрос лучше молча созданного дубля
                and e.get("requested", e.get("total")) in ((requested,) if e.get("requestedPayable") else (requested, *legacy))
                and e.get("date")
                and abs((date.fromisoformat(bill_date) - date.fromisoformat(e["date"])).days) <= DUP_DAYS
            ]
        if dups:
            raise ElbaError(f"похожий счёт уже есть в журнале: {dups}. Если это не повтор — allow_duplicate=true")
    ph_items = _resolve_placeholders(org, template_id, placeholders, inherited=inherited_placeholders, doc_type="bill")
    body = {
        "date": bill_date,
        "number": number,
        "comment": comment,
        "contractorId": contractor_id,
        "bankAccountId": _bank_account(org, bank_account_id),
        "templateId": template_id,
        "placeholderItems": ph_items,
        "withNDS": with_nds,
        "sumsWithNDS": sums,
        "warehouseItems": rows,
    }
    _, res = _request("POST", f"/organizations/{org}/bills", {k: v for k, v in body.items() if v is not None})
    # дальше счёт уже создан: никакая ошибка не должна скрыть его id, иначе повтор заведёт второй
    try:
        out = elba_get_bill(res["id"])
    except Exception as e:  # не только ElbaError: пустой ответ, обрыв — id всё равно возвращается
        out = {"id": res["id"], "created": True,
               "warning": f"счёт создан, но не прочитан — не создавайте заново, проверьте elba_get_bill: {e}"}
    try:
        _track({"contractorId": contractor_id, "date": bill_date, **out}, project,
               requested=requested, requestedPayable=True)
    except Exception as e:
        out["journalWarning"] = f"счёт создан, но не записан в журнал ({e}) — добавьте elba_track_bill"
    return out


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _bills_by_number(number: str) -> list[dict]:
    """Счета журнала с этим номером — кратко, для выбора пользователем."""
    with _journal(write=False) as j:
        return [{"id": bid, **{k: e.get(k) for k in ("number", "date", "contractor", "total", "status", "project")}}
                for bid, e in j["bills"].items() if str(e.get("number") or "").strip() == number]


@_tool(_READ)
def elba_get_bill(bill_id: str) -> dict:
    """Счёт по id: номер, позиции, сумма, заполненные теги шаблона (placeholderItems и словарь placeholders)
    и статус оплаты (notPaid, paid, partiallyPaid, rejected, overdue).
    total — null, если Эльба не вернула сумму хотя бы одной позиции. Счёт из журнала обновляется в журнале.
    Вместо id можно передать номер счёта (ищется в журнале; несколько счетов с этим номером — ошибка со списком)
    или id либо адрес публичной ссылки на счёт из журнала.
    webEditUrl — редактор счёта в Эльбе для владельца, НЕ для клиента: API не умеет менять счёт, правка — там;
    после правки вызовите elba_get_bill снова, чтобы обновить журнал."""
    value, by_number = bill_id.strip(), None
    try:
        found = _bill_by_link(value)
    except Exception:
        found = None  # журнал — вспомогательный: без него счёт ищется по id как есть
    if found:
        bid, kind = found
        if kind:
            name = {"act": "акта", "upd": "УПД"}[kind]
            raise ElbaError(f"{bill_id} — ссылка на документ {name} по счёту {bid}, а не id счёта; "
                            f"счёт — elba_get_bill(\"{bid}\")")
        value = bid
    elif not _is_uuid(value):
        try:
            hits = _bills_by_number(value)
        except Exception:
            hits = []  # журнал не читается — ищем как id
        if len(hits) > 1:
            # номера не уникальны (нумерация сбрасывается по годам): молча выбранный счёт мог быть не тем
            raise ElbaError(f"счетов с номером {value} в журнале {len(hits)}: {hits} — "
                            "уточните у пользователя, какой, и передайте его id")
        if hits:
            value, by_number = hits[0]["id"], value
    try:
        bill = _fetch_bill(value)
    except ElbaError as e:
        if _is_uuid(value):
            raise
        raise ElbaError(f"{e}. Счёта с номером {value} нет в журнале — если он выставлен в Эльбе вручную, "
                        "добавьте его elba_track_bill по id (id — в адресе счёта в Эльбе)") from None
    bill_id = value
    bill["webEditUrl"] = ("https://elba.kontur.ru/Business/Documents/DocumentEditing/EditDocument"
                          f"?id={urllib.parse.quote(bill_id)}&type=Bill")
    journal_ok = True
    try:
        _track(bill, only_existing=True)
    except Exception:
        journal_ok = False  # журнал — вспомогательный: его сбой не должен скрыть счёт, в том числе только что созданный
    if by_number and str(bill.get("number") or "").strip() != by_number:
        # номер в журнале устарел (счёт перенумеровали в Эльбе) — не выдавать другой счёт за запрошенный
        state = "журнал обновлён" if journal_ok else "журнал обновить не удалось"
        raise ElbaError(f"в журнале счёт {bill_id} записан под №{by_number}, а в Эльбе у него №{bill.get('number')} — "
                        f"{state}; уточните у пользователя, какой счёт нужен")
    return bill


@_tool(_UPDATE, hint="счёт или project могли не записаться в журнал — повторите вызов, он идемпотентен")
def elba_track_bill(bill_id: str, project: str | None = None) -> dict:
    """Добавить в журнал счёт, выставленный не через этот сервер (в Эльбе вручную или до появления журнала).
    Этим же инструментом можно обновить project у уже отслеживаемого счёта."""
    return _track(_fetch_bill(bill_id), project)


@_tool(ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True),
       hint="запись журнала могла не удалиться — повторите вызов")
def elba_untrack_bill(bill_id: str, force: bool = False) -> dict:
    """Убрать счёт из журнала. Нужно, когда счёт удалён в Эльбе вручную: иначе он ломает долг в elba_unpaid
    (debt null) и завышает elba_report. Счёт, который в Эльбе есть, убирается только с force=true —
    отменённый (rejected) убирать не нужно, отчёты его не считают. Вернуть в журнал — elba_track_bill
    (запись вернётся с прежними актом, УПД и ссылками)."""
    entry = _tracked(bill_id)
    if entry is None:
        raise ElbaError(f"счёта {bill_id} нет в журнале")
    code, bill = _request("GET", f"/organizations/{_org()}/bills/{bill_id}", accept=(404,))
    if code != 404 and not force:
        raise ElbaError(f"счёт №{bill.get('number')} есть в Эльбе (статус {bill.get('status')}) — "
                        "из журнала убирается только удалённый; убрать всё равно — force=true")
    with _journal() as j:
        removed = j["bills"].pop(bill_id, None)
        if removed is not None:  # акт, УПД и ссылки вернутся при elba_track_bill
            j.setdefault("untracked", {})[bill_id] = removed
    return {"id": bill_id, "removed": removed is not None, "deletedInElba": code == 404,
            "entry": removed or entry}


def _hint_404(errors: list[dict]) -> list[dict]:
    """Счёт, удалённый в Эльбе вручную, навсегда даёт 404 — подсказать, как убрать его из журнала."""
    for e in errors:
        if "HTTP 404" in e["error"]:
            e["hint"] = f"счёта нет в Эльбе — если он удалён, уберите его из журнала: elba_untrack_bill(\"{e['id']}\")"
    return errors


@_tool(_READ)
def elba_unpaid(recheck_all: bool = False) -> dict:
    """Неоплаченные счета из журнала со статусом из Эльбы и оплаченной частью из ленты оплат.
    Оплаченные и отменённые перечитываются, если лента расходится с журналом; recheck_all=true — все.
    Возвращает счета (номер, клиент, проект, сумма, оплачено, дней с даты счёта, ссылка) и общий долг;
    debt — null, если хоть одна сумма неизвестна или счёт не перечитался."""
    latest = _latest_payments(_org())
    with _journal(write=False) as j:
        existing = {bid: dict(e) for bid, e in j["bills"].items()}
    ids = [bid for bid, e in existing.items()
           if recheck_all or e.get("status") not in ("paid", "rejected")
           or (bid in latest and latest[bid]["billStatus"] != e.get("status"))]
    fresh, errors = _refresh_bills(ids, existing)
    with _journal(write=False) as j:
        entries = {bid: dict(j["bills"][bid]) for bid in ids if bid in j["bills"]}
    rows = []
    for bid, e in entries.items():
        if fresh.get(bid):
            _merge_fresh(e, fresh[bid])
        if e.get("status") not in ("paid", "rejected"):
            rows.append({"id": bid, **e})
    for r in rows:
        r["paid"] = _paid(r, latest)
        if r.get("date"):
            r["days"] = (date.today() - date.fromisoformat(r["date"])).days
    rows.sort(key=lambda r: r.get("date") or "")
    known = not errors and all(r.get("total") is not None and r["paid"] is not None for r in rows)
    return {
        "bills": rows,
        "debt": round(sum(r["total"] - r["paid"] for r in rows), 2) if known else None,
        "errors": _hint_404(errors),
    }


@_tool(_READ)
def elba_report(
    project: str | None = None,
    contractor_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    number: str | None = None,
    status: BillStatus | None = None,
) -> dict:
    """Сводка по журналу счетов: сколько выставлено, оплачено и не оплачено, сколько счетов закрыто актом или УПД —
    всего и по проектам, плюс список счетов (по нему же счёт находят по номеру).
    Фильтры: project, contractor_id, date_from, date_to (ГГГГ-ММ-ДД, по дате счёта), number (номер счёта),
    status (notPaid, paid, partiallyPaid, rejected, overdue; без status отменённые не считаются).
    Статусы — из журнала; счета, у которых лента оплат с журналом расходится, перечитываются из Эльбы.
    Оплаченная часть — из ленты. Суммы null, если какую-то узнать не удалось; errors — счета, что не перечитались.
    byProject — список, project null — счета без проекта."""
    date_from = _iso_date(date_from or None, "date_from")  # строки сравниваются: кривая дата молча дала бы не то
    date_to = _iso_date(date_to or None, "date_to")
    latest = _latest_payments(_org())
    with _journal(write=False) as j:
        existing = {bid: dict(e) for bid, e in j["bills"].items()}
    stale_ids = [
        bid for bid, e in existing.items()
        if (p := latest.get(bid)) and (p["billStatus"] != e.get("status") or p["billSum"] != e.get("total"))
    ]
    fresh, errors = _refresh_bills(stale_ids, existing)
    err_ids = {e["id"] for e in errors}
    with _journal(write=False) as j:
        rows = [{"id": bid, **e} for bid, e in j["bills"].items()]
    for r in rows:
        if r["id"] in fresh:
            _merge_fresh(r, fresh[r["id"]])
        elif r["id"] in err_ids:
            r["stale"] = True
    num = str(number).strip() if number is not None else None
    rows = [r for r in rows
            if (r.get("stale") or (r.get("status") != "rejected" if status is None else r.get("status") == status))
            and (project is None or r.get("project") == project)
            and (contractor_id is None or r.get("contractorId") == contractor_id)
            and (num is None or str(r.get("number") or "") == num)
            and (not date_from or (r.get("date") or "") >= date_from)
            and (not date_to or (r.get("date") or "9999") <= date_to)]
    for r in rows:
        r["paid"] = None if r.get("stale") else _paid(r, latest)
    rows.sort(key=lambda r: r.get("date") or "")

    def summary(part: list[dict]) -> dict:
        # сумма устаревшей строки (stale) могла измениться в Эльбе — итог неизвестен
        billed = _sum([None if r.get("stale") else r.get("total") for r in part])
        paid = _sum([r["paid"] for r in part])
        return {"bills": len(part), "billed": billed, "paid": paid,
                "unpaid": round(billed - paid, 2) if billed is not None and paid is not None else None,
                "withAct": sum(1 for r in part if r.get("act")), "withUpd": sum(1 for r in part if r.get("upd"))}

    projects = sorted({r.get("project") for r in rows}, key=lambda p: (p is None, p or ""))
    return {
        "total": summary(rows),
        "byProject": [{"project": p, **summary([r for r in rows if r.get("project") == p])} for p in projects],
        "bills": rows,
        "errors": _hint_404(errors),
    }


@_tool(_CREATE, hint="отметка ленты оплат не сдвинулась — повторите вызов")
def elba_payment_news() -> dict:
    """Оплаты по счетам с прошлой проверки (лента новостей Эльбы): счёт, статус, сумма счёта и сколько пришло.
    Обновляет статусы в журнале. Первый вызов включает ленту в Эльбе и ставит отметку в её конец — история не выводится."""
    org = _org()
    with _exclusive():
        with _journal(write=False) as j:
            start = j.get("news_offset")
            subscribed = j.get("newsSubscribed")
            known = {bid: dict(e) for bid, e in j["bills"].items()}
        if not subscribed:
            # включатель накопления ленты (не вебхук); повторный вызов отвечает 204 и ленту не трогает
            # (проверено на живом API 04.12.2026). Отметка — отдельно от курсора: журнал прошлой версии
            # с курсором тоже включит ленту. Сбой — ошибка до сдвига курсора, следующий вызов повторит
            _request("POST", f"/organizations/{org}/document-news/subscription")
        news = _news(org, start or 0)
        payments = [n["newsContent"] for n in news if n.get("newsType") == "billPaymentNews"]
        out, cname_cache = [], {}
        for p in payments if start is not None else []:
            row = {"billId": p["billId"], "status": p["billStatus"], "sum": p["billSum"],
                   "paid": p["relatedPaymentsSum"]}
            entry = known.get(p["billId"])
            if entry is None:  # счёт не из журнала — номер и клиента берём из Эльбы
                try:
                    bill = _request("GET", f"/organizations/{org}/bills/{p['billId']}")[1]
                    cid = bill.get("contractorId")
                    if cid and cid not in cname_cache:
                        cname_cache[cid] = _contractor_name(cid)
                    entry = {"number": bill.get("number"), "date": (bill.get("date") or "")[:10],
                             "contractor": cname_cache.get(cid), "inJournal": False}
                except Exception:  # без номера оплата всё равно выводится
                    entry = {"inJournal": False}
            row.update({k: entry[k] for k in ("number", "date", "contractor", "project", "inJournal") if k in entry})
            out.append(row)
        # курсор двигается последним, когда результат уже собран
        with _journal() as j:
            for p in payments:
                entry = j["bills"].get(p["billId"])
                if entry is not None:
                    entry.update(status=p["billStatus"], total=p["billSum"], paid=p["relatedPaymentsSum"])
            j["news_offset"] = max(n["id"] for n in news) + 1 if news else (start or 0)
            j["newsSubscribed"] = True
    if start is None:
        return {"initialized": True, "skipped": len(news),
                "message": "отметка поставлена в конец ленты; следующий вызов покажет новые оплаты"}
    return {"payments": out}


@_tool(_CREATE)
def elba_create_act(
    contractor_id: str,
    items: list[BillItem],
    act_date: str | None = None,
    number: str | None = None,
    reason_name: str | None = None,
    reason_number: str | None = None,
    reason_date: str | None = None,
    with_nds: bool = False,
    nds_rate: NdsRate | None = None,
    bank_account_id: str | None = None,
    template_id: str | None = None,
    placeholders: dict[str, PlaceholderValue] | None = None,
    sums_with_nds: bool = False,
    bill_id: str | None = None,
    allow_duplicate: bool = False,
) -> dict:
    """Создать акт выполненных работ. items — как в elba_create_bill.
    При with_nds=true укажите общий nds_rate или "nds_rate" у каждой позиции — ставка сама не подставляется;
    sums_with_nds — как в elba_create_bill (по умолчанию НДС сверху цены).
    Основание (например «Счёт», номер и дата счёта) — reason_name, reason_number, reason_date (ГГГГ-ММ-ДД);
    номер и дату основания без reason_name Эльба не принимает.
    bank_account_id — как в elba_create_bill. template_id — шаблон акта из elba_templates.
    placeholders — значения тегов шаблона (дефолты из ELBA_PLACEHOLDERS; незаполненный или лишний тег — ошибка).
    Акт с теми же позициями, что в счёте, — elba_act_from_bill. Позиции другие — передайте bill_id (id счёта): акт
    отметится у счёта в журнале (его видит elba_report), основание «Счёт № от» и банковский счёт возьмутся из счёта,
    если не заданы; клиент, ставка и способ начисления НДС — как в счёте. Второй акт по тому же счёту — allow_duplicate=true.
    Банк заказчика в акте остаётся пустым, даже если счёт есть в карточке клиента: API его не принимает. Нужен —
    владелец открывает акт в Эльбе («Редактировать» → «Сохранить») до отправки клиенту и проверяет, что банк появился."""
    rows = _items(items, with_nds=with_nds, nds_rate=nds_rate)
    sums = _sums_with_nds(with_nds, sums_with_nds)
    act_date = _iso_date(act_date, "act_date")
    reason_name, reason_number, reason_date = _reason(reason_name, reason_number, reason_date)
    org = _org()
    template_id = (template_id or "").strip() or None
    ph_items = _resolve_placeholders(org, template_id, placeholders, doc_type="act")
    body = {
        "date": act_date or date.today().isoformat(),
        "number": number,
        "contractorId": contractor_id,
        "templateId": template_id,
        "placeholderItems": ph_items,
        "withNDS": with_nds,
        "sumsWithNDS": sums,
        "reasonName": reason_name,
        "reasonNumber": reason_number,
        "reasonDate": reason_date,
        "warehouseItems": rows,
    }
    return _post_closing("act", "acts", body, with_nds, bank_account_id, bill_id, allow_duplicate)


def _post_closing(kind: str, path: str, body: dict, with_nds: bool, bank_account_id: str | None,
                  bill_id: str | None, allow_duplicate: bool) -> dict:
    """Создать акт или УПД со своими позициями; с bill_id — ещё и отметить его у счёта в журнале."""
    org = _org()
    if bill_id is None:
        body["bankAccountId"] = _bank_account(org, bank_account_id)
        return _request("POST", f"/organizations/{org}/{path}", {k: v for k, v in body.items() if v is not None})[1]
    bill_id = bill_id.strip()
    if not bill_id:  # потерянный id не должен молча дать документ без сверки со счётом
        raise ElbaError("bill_id пустой — укажите id счёта или не передавайте bill_id вовсе")
    with _exclusive():
        bill = _closing_bill(bill_id, kind, allow_duplicate)
        name = bill.get("number") or bill_id
        if bill["contractorId"] != body["contractorId"]:
            raise ElbaError(f"в счёте {name} другой контрагент ({bill['contractorId']}) — проверьте contractor_id и bill_id")
        if bool(bill.get("withNDS")) != with_nds:
            raise ElbaError(f"счёт {name} {'с НДС' if bill.get('withNDS') else 'без НДС'}, а документ — наоборот: "
                            "проверьте with_nds")
        if with_nds:
            if bool(bill.get("sumsWithNds")) != bool(body["sumsWithNDS"]):
                raise ElbaError(f"в счёте {name} НДС {'в том числе' if bill.get('sumsWithNds') else 'сверху цены'}, "
                                "а в документе — наоборот: проверьте sums_with_nds")
            rates = {i.get("ndsRate") for i in bill.get("warehouseItems") or []}
            extra = {i["ndsRate"] for i in body["warehouseItems"]} - rates
            if extra and None not in rates:  # ставку Эльба может не вернуть — тогда сверять не с чем
                raise ElbaError(f"ставок {', '.join(sorted(extra))} нет в счёте {name} (там {', '.join(sorted(rates))}) — "
                                "проверьте nds_rate")
        body["bankAccountId"] = _bank_account(org, bank_account_id or bill.get("bankAccountId"))
        if not body["reasonName"]:
            body.update(_bill_reason(bill))
        return _post_from_bill(bill, kind, path, body)


def _bill_reason(bill: dict) -> dict:
    return {"reasonName": "Счёт", "reasonNumber": bill.get("number"), "reasonDate": (bill.get("date") or "")[:10] or None}


def _closing_bill(bill_id: str, kind: str, allow_duplicate: bool) -> dict:
    """Счёт, по которому можно сделать акт или УПД: не закрыт таким же документом, не отменён, с контрагентом."""
    bill = _request("GET", f"/organizations/{_org()}/bills/{bill_id}")[1]
    with _journal(write=False) as j:  # id — из ответа Эльбы: им же помечается журнал; архив — _track вернёт запись из него
        entry = {**(j.get("untracked") or {}), **j["bills"]}.get(bill["id"], {})
    if not isinstance(entry, dict):
        raise ElbaError(f"запись счёта {bill.get('number') or bill_id} в журнале повреждена — не проверить, есть ли уже "
                        "такой документ; восстановите журнал из резервной копии")
    if entry.get(kind) and not allow_duplicate:
        raise ElbaError(f"по счёту {entry.get('number')} уже создан документ {entry[kind]}. "
                        "Если нужен второй — allow_duplicate=true")
    if bill.get("status") == "rejected":
        raise ElbaError(f"счёт {bill.get('number') or bill_id} отменён — закрывающий документ по нему не создаётся")
    if not bill.get("contractorId"):
        raise ElbaError(f"в счёте {bill.get('number') or bill_id} нет контрагента — укажите его в Эльбе")
    return bill


def _from_bill(bill_id: str, kind: str, allow_duplicate: bool) -> tuple[dict, dict]:
    """Общая часть акта и УПД по счёту: клиент, банковский счёт, позиции, основание «Счёт № от»."""
    org = _org()
    bill = _closing_bill(bill_id, kind, allow_duplicate)
    # Эльба отдаёт эти поля nullable; без них документ вышел бы без цены или единицы
    need = ("productName", "unitName", "quantity", "price") + (("ndsRate",) if bill.get("withNDS") else ())
    if any(i.get(k) is None for i in bill.get("warehouseItems") or [] for k in need):
        raise ElbaError(f"Эльба вернула позиции счёта без {', '.join(need)} — создайте документ "
                        "elba_create_act / elba_create_upd с явными позициями и bill_id")
    items = [{k: v for k, v in {
        "productName": i.get("productName"),
        "unitName": i.get("unitName"),
        "quantity": i.get("quantity"),
        "price": i.get("price"),
        "discount": i.get("discount"),
        "ndsRate": i.get("ndsRate") if bill.get("withNDS") else None,
    }.items() if v is not None} for i in bill.get("warehouseItems") or []]
    if not items:
        raise ElbaError(f"в счёте {bill_id} нет позиций")
    body = {
        "contractorId": bill.get("contractorId"),
        "bankAccountId": bill.get("bankAccountId") or _no_bank_in_bill(org, bill),
        "sumsWithNDS": bill.get("sumsWithNds") if bill.get("withNDS") else None,
        "withDiscount": bill.get("withDiscount"),
        **_bill_reason(bill),
        "warehouseItems": items,
    }
    return bill, body


def _no_bank_in_bill(org: str, bill: dict) -> None:
    """В счёте нет банковского счёта: при одном открытом Эльба поставит его же, при нескольких — не угадывать."""
    opened = _open_accounts(org)
    if len(opened) > 1:
        raise ElbaError(f"в счёте {bill.get('number')} не указан банковский счёт, а открытых {len(opened)} — "
                        "укажите его в счёте в Эльбе или создайте документ elba_create_act / elba_create_upd")
    return None


def _post_from_bill(bill: dict, kind: str, path: str, body: dict) -> dict:
    res = _request("POST", f"/organizations/{_org()}/{path}", {k: v for k, v in body.items() if v is not None})[1]
    out = {"id": res["id"], "basedOnBill": bill.get("number")}
    try:
        _track(bill, **{kind: res["id"]})
    except Exception as e:
        out["journalWarning"] = f"документ создан, но не отмечен в журнале счёта: {e}"
    return out


@_tool(_CREATE)
def elba_act_from_bill(
    bill_id: str,
    act_date: str | None = None,
    number: str | None = None,
    template_id: str | None = None,
    placeholders: dict[str, PlaceholderValue] | None = None,
    allow_duplicate: bool = False,
) -> dict:
    """Акт по выставленному счёту: позиции, клиент и банковский счёт берутся из счёта, основание — «Счёт № от».
    act_date — ГГГГ-ММ-ДД, по умолчанию сегодня. placeholders — теги шаблона template_id (дефолты из ELBA_PLACEHOLDERS).
    Второй акт по тому же счёту — только с allow_duplicate=true.
    Банк заказчика в акте остаётся пустым — см. elba_create_act."""
    act_date = _iso_date(act_date, "act_date")
    with _exclusive():
        bill, body = _from_bill(bill_id, "act", allow_duplicate)
        template_id = (template_id or "").strip() or None
        ph_items = _resolve_placeholders(_org(), template_id, placeholders, doc_type="act")
        body.update(date=act_date or date.today().isoformat(), number=number,
                    templateId=template_id, placeholderItems=ph_items, withNDS=bill.get("withNDS"))
        return _post_from_bill(bill, "act", "acts", body)


@_tool(_CREATE)
def elba_create_upd(
    contractor_id: str,
    items: list[UpdItem],
    with_nds: bool = False,
    nds_rate: NdsRate | None = None,
    upd_date: str | None = None,
    number: str | None = None,
    reason_name: str | None = None,
    reason_number: str | None = None,
    reason_date: str | None = None,
    bank_account_id: str | None = None,
    sums_with_nds: bool = False,
    bill_id: str | None = None,
    allow_duplicate: bool = False,
) -> dict:
    """Создать УПД. items — как в elba_create_bill, плюс "type": "service" (по умолчанию) или "product".
    with_nds — УПД со счётом-фактурой (статус 1), без — только передаточный документ (статус 2).
    nds_rate — ставка при with_nds (общая или у каждой позиции): withoutNds, nds0, nds5, nds10, nds20, nds22.
    sums_with_nds — как в elba_create_bill (по умолчанию НДС сверху цены).
    Основание — reason_name, reason_number, reason_date, как в elba_create_act.
    УПД с позициями счёта — elba_upd_from_bill; с другими позициями — bill_id и allow_duplicate, как в elba_create_act."""
    rows = _items(items, with_nds=with_nds, nds_rate=nds_rate, upd=True)
    sums = _sums_with_nds(with_nds, sums_with_nds)
    upd_date = _iso_date(upd_date, "upd_date")
    reason_name, reason_number, reason_date = _reason(reason_name, reason_number, reason_date)
    body = {
        "date": upd_date or date.today().isoformat(),
        "number": number,
        "status": "status1" if with_nds else "status2",
        "contractorId": contractor_id,
        "sumsWithNDS": sums,
        "reasonName": reason_name,
        "reasonNumber": reason_number,
        "reasonDate": reason_date,
        "warehouseItems": rows,
    }
    return _post_closing("upd", "universal-transfer-documents", body, with_nds, bank_account_id, bill_id, allow_duplicate)


@_tool(_CREATE)
def elba_upd_from_bill(
    bill_id: str,
    upd_date: str | None = None,
    number: str | None = None,
    product_type: ProductType = "service",
    allow_duplicate: bool = False,
) -> dict:
    """УПД по выставленному счёту: позиции, клиент, банковский счёт и НДС берутся из счёта, основание — «Счёт № от».
    Счёт с НДС даёт УПД со счётом-фактурой (статус 1), без НДС — статус 2.
    product_type — service (по умолчанию) или product для всех позиций. Второй УПД по счёту — allow_duplicate=true."""
    upd_date = _iso_date(upd_date, "upd_date")
    with _exclusive():
        bill, body = _from_bill(bill_id, "upd", allow_duplicate)
        for i in body["warehouseItems"]:
            i["productType"] = product_type
        body.update(date=upd_date or date.today().isoformat(), number=number,
                    status="status1" if bill.get("withNDS") else "status2")
        return _post_from_bill(bill, "upd", "universal-transfer-documents", body)


def _find_link_slot(bills: dict, document_id: str) -> tuple[str, str] | None:
    """Найти запись журнала и префикс ключей ссылки для счёта (''), акта ('act') или УПД ('upd')."""
    if document_id in bills:
        return document_id, ""
    for bid, e in bills.items():
        if e.get("act") == document_id:
            return bid, "act"
        if e.get("upd") == document_id:
            return bid, "upd"
    return None


def _bill_by_link(value: str) -> tuple[str, str] | None:
    """Счёт из журнала, если value — не id счёта, а id или адрес ссылки на счёт (''), акт ('act') или УПД ('upd')."""
    with _journal(write=False) as j:
        bills = j["bills"]
    if not value or value in bills:
        return None
    bare = value.lower().replace("-", "")
    for bid, e in bills.items():
        for prefix in ("", "act", "upd"):
            k_url, k_id, _ = _link_keys(prefix)
            lid = e.get(k_id) or _link_id(e.get(k_url))  # в старых записях журнала только адрес
            # адрес — только целиком: чужой адрес с тем же хвостом не должен дать счёт
            if value == e.get(k_url) or (lid and bare == lid.lower().replace("-", "")):
                return bid, prefix
    return None


def _link_keys(prefix: str) -> tuple[str, str, str]:
    if not prefix:
        return "link", "linkId", "linkPublished"
    return f"{prefix}Link", f"{prefix}LinkId", f"{prefix}LinkPublished"


def _is_bill(org: str, document_id: str, slot: tuple[str, str] | None) -> bool:
    """Счёт ли документ: по журналу, иначе — отдаёт ли его Эльба как счёт. QR-оплата есть только у счетов:
    на акте или УПД isQrCodeEnabled=true даёт HTTP 400."""
    if slot is not None:
        return slot[1] == ""
    code, _ = _request("GET", f"/organizations/{org}/bills/{document_id}", accept=(404,))
    return code != 404


def _existing_link_id(res: object) -> str | None:
    """Эльба на повторное создание отвечает 409 с id уже созданной ссылки."""
    if isinstance(res, dict):
        return res.get("id") or res.get("linkId")
    if isinstance(res, str) and res.strip().strip('"'):
        return res.strip().strip('"')
    return None


@_tool(_CREATE, hint="ссылка могла создаться — повторный вызов вернёт её же")
def elba_document_link(document_id: str, with_signatures: bool = True, qr_payment: bool | None = None) -> dict:
    """Публичная ссылка на счёт, акт или УПД — её отправляют клиенту, по ней документ открывается и скачивается в PDF.
    with_signatures — с печатью и подписью (их нужно загрузить в Эльбе, иначе HTTP 400).
    qr_payment — оплата по QR, только для счетов; по умолчанию включена у счёта и выключена у акта и УПД.
    Ссылка у документа одна: если она уже есть, возвращается она (existing=true) с прежними настройками.
    Ссылка на счёт (а также на созданные по нему акт или УПД) сохраняется в журнале."""
    org = _org()
    try:
        with _journal(write=False) as j:
            slot = _find_link_slot(j["bills"], document_id)
    except Exception:
        slot = None  # журнал — вспомогательный: тип документа узнаем у Эльбы
    if qr_payment is None:
        qr_payment = _is_bill(org, document_id, slot)
    body = {
        "documentId": document_id,
        "published": True,
        "withSignatures": with_signatures,
        "isQrCodeEnabled": qr_payment,
    }
    code, res = _request("POST", f"/organizations/{org}/document-links", body, accept=(409,))
    if code == 409:
        link_id = _existing_link_id(res)
        if not link_id:
            raise ElbaError(f"ссылка на документ уже есть, но Эльба не вернула её id: {str(res)[:300]}")
        url = (_request("GET", f"/organizations/{org}/document-links/{link_id}")[1] or {}).get("url")
        res = {"id": link_id, "url": url, "existing": True,
               "warning": "ссылка создана раньше и сохранила прежние настройки (печать, QR, публикация); "
                          "если её снимали с публикации — верните elba_link_publish(published=true)"}
    try:
        with _journal(write=False) as j:
            known = _find_link_slot(j["bills"], document_id) is not None
        if res.get("url") and known:  # документ не из журнала — журнал не перезаписывается
            with _journal() as j:
                # место — заново, под блокировкой записи: пока шёл запрос, по счёту мог появиться новый акт,
                # и ссылка старого не должна попасть в его поля
                now = _find_link_slot(j["bills"], document_id)
                if now is not None:
                    k_url, k_id, k_pub = _link_keys(now[1])
                    # у прежней ссылки (409) публикация неизвестна — null, а не «опубликована»
                    j["bills"][now[0]].update({k_url: res["url"], k_id: res.get("id"), k_pub: None if code == 409 else True})
    except Exception:
        pass  # ссылка важнее журнала
    return res


def _link_id(url: str | None) -> str | None:
    """id ссылки — 32 hex в конце её адреса (…/Documents/<id>); нужен для записей журнала без linkId."""
    tail = (url or "").rstrip("/").rsplit("/", 1)[-1].lower()
    if len(tail) != 32 or any(c not in "0123456789abcdef" for c in tail):
        return None
    return f"{tail[:8]}-{tail[8:12]}-{tail[12:16]}-{tail[16:20]}-{tail[20:]}"


@_tool(_UPDATE, hint="публикация ссылки могла измениться, откройте ссылку и проверьте")
def elba_link_publish(
    document_id: str | None = None,
    link_id: str | None = None,
    published: bool = False,
    with_signatures: bool = True,
    qr_payment: bool | None = None,
) -> dict:
    """Снять публичную ссылку с публикации (published=false, по умолчанию) или вернуть её (published=true).
    Снимать, когда счёт отменён: иначе клиент откроет и оплатит его по старой ссылке.
    link_id — из elba_document_link; для счёта, акта или УПД из журнала достаточно document_id.
    API не отдаёт текущие настройки ссылки, поэтому with_signatures и qr_payment задаются заново;
    qr_payment по умолчанию — как в elba_document_link (у счёта включена, у акта и УПД выключена)."""
    slot, entry = None, None
    if document_id:
        with _journal(write=False) as j:
            slot = _find_link_slot(j["bills"], document_id)
            if slot:
                entry = dict(j["bills"][slot[0]])
    elif link_id:  # и при явном qr_payment: linkPublished в журнале должен обновиться
        try:
            slot = _bill_by_link(link_id)  # ссылка из журнала: известно, на какой документ
        except Exception:
            slot = None  # журнал не нужен, чтобы снять ссылку по известному id
    if not link_id and slot and entry:
        k_url, k_id, _ = _link_keys(slot[1])
        link_id = entry.get(k_id) or _link_id(entry.get(k_url))
    if not link_id:
        raise ElbaError("не знаю id ссылки: укажите link_id (его вернул elba_document_link)")
    if qr_payment is None:
        if slot is None and not document_id:
            if published:
                raise ElbaError("ссылки нет в журнале — укажите document_id или qr_payment (true только для счёта)")
            qr_payment = False  # снятая ссылка не открывается, QR не важен — снятие не ждёт типа документа
        else:
            qr_payment = _is_bill(_org(), document_id, slot)
    body = {"isPublished": published, "withSignatures": with_signatures, "isQrCodeEnabled": qr_payment}
    _request("PUT", f"/organizations/{_org()}/document-links/{link_id}", body)
    out = {"linkId": link_id, "published": published}
    if slot is not None:
        bid, prefix = slot
        _, k_id, k_pub = _link_keys(prefix)
        try:
            with _journal() as j:
                if bid in j["bills"]:
                    j["bills"][bid].update({k_id: link_id, k_pub: published})
        except Exception as e:
            out["journalWarning"] = f"ссылка изменена, журнал — нет: {e}"
    return out


@_tool(_CREATE)
def elba_repeat_bill(
    bill_id: str,
    bill_date: str | None = None,
    items: list[BillItem] | None = None,
    comment: str | None = None,
    number: str | None = None,
    placeholders: dict[str, PlaceholderValue] | None = None,
    allow_duplicate: bool = False,
) -> dict:
    """Новый счёт по образцу прошлого: тот же клиент, позиции, НДС (и «в том числе» или сверху), банковский счёт,
    шаблон, теги шаблона и проект.
    items — заменить позиции (формат elba_create_bill). Без items позиции копируются — проверьте названия:
    в них может остаться прошлый месяц. placeholders — переопределить теги шаблона поверх тегов исходного счёта.
    bill_date — по умолчанию сегодня. Дубли ловятся как в elba_create_bill."""
    bill_date = _iso_date(bill_date, "bill_date")
    bill = _request("GET", f"/organizations/{_org()}/bills/{bill_id}")[1]
    src = bill.get("warehouseItems") or []
    if not bill.get("contractorId"):
        raise ElbaError(f"в счёте {bill.get('number') or bill_id} нет контрагента — повтор невозможен")
    if items is not None and bill.get("withNDS") and any(it.get("nds_rate") is None for it in items):
        # для позиций без nds_rate подставляем единую ставку образца
        rates = {i.get("ndsRate") for i in src}
        if len(rates) != 1 or None in rates:
            raise ElbaError("в образце ставки НДС разные или неизвестны — укажите nds_rate у каждой позиции")
        rate = rates.pop()
        items = [{**it, "nds_rate": rate} if it.get("nds_rate") is None else it for it in items]
    if items is None:
        # скидки elba_create_bill не передаёт — копия разошлась бы с образцом по сумме
        if bill.get("withDiscount") or any(i.get("discount") for i in src):
            raise ElbaError("в счёте скидка — передайте items явно")
        # неизвестное количество иначе молча станет 1; при НДС обязательна ставка
        need = ("productName", "quantity", "price") + (("ndsRate",) if bill.get("withNDS") else ())
        if any(i.get(k) is None for i in src for k in need):
            raise ElbaError(f"Эльба вернула позиции без {', '.join(need)} — передайте items явно")
        items = [{k: v for k, v in {
            "name": i.get("productName"), "unit": i.get("unitName"), "quantity": i.get("quantity"),
            "price": i.get("price"), "nds_rate": i.get("ndsRate") if bill.get("withNDS") else None,
        }.items() if v is not None} for i in src]
    if not items:
        raise ElbaError(f"в счёте {bill_id} нет позиций")
    project = (_tracked(bill_id) or {}).get("project")
    with _exclusive():
        return _create_bill(bill.get("contractorId"), items, bill_date, number, comment, bool(bill.get("withNDS")),
                            None, bill.get("bankAccountId"), bill.get("templateId"), placeholders, project,
                            allow_duplicate, inherited_placeholders=bill.get("placeholderItems"),
                            # null у образца — не false: решает Эльба, как в исходном счёте
                            sums_with_nds=bill.get("sumsWithNds") if bill.get("withNDS") else None)


def _fns(req: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ElbaError(f"ФНС: HTTP {e.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise ElbaError(f"ФНС: {type(e).__name__} {e}") from None


@_tool(_READ)
def elba_lookup_inn(inn: str) -> list[dict]:
    """Реквизиты организации или ИП по ИНН из ЕГРЮЛ/ЕГРИП ФНС (egrul.nalog.ru, без ключа):
    полное и краткое название, КПП, ОГРН, руководитель, дата регистрации, дата прекращения деятельности.
    Адреса поиск ФНС не отдаёт. Для elba_create_contractor: name — полное название, short_name — краткое.
    Сверьте с реквизитами от клиента; terminated — деятельность прекращена, счёт такому лицу выставлять нельзя."""
    inn = inn.strip()
    if not inn.isdigit() or len(inn) not in (10, 12):
        raise ElbaError("ИНН — 10 цифр у организации, 12 у ИП")
    headers = {"User-Agent": f"elba-mcp/{__version__}", "Accept": "application/json"}
    first = _fns(urllib.request.Request("https://egrul.nalog.ru/", method="POST", headers=headers,
                                        data=urllib.parse.urlencode({"query": inn}).encode()))
    if first.get("captchaRequired") or not first.get("t"):
        raise ElbaError("ФНС просит капчу — повторите позже или возьмите реквизиты у клиента")
    for _ in range(5):  # результат готовится на стороне ФНС, обычно сразу
        res = _fns(urllib.request.Request(f"https://egrul.nalog.ru/search-result/{first['t']}", headers=headers))
        if "rows" in res:
            break
        time.sleep(0.5)
    else:
        raise ElbaError("ФНС не вернула результат поиска")
    return [{k: v for k, v in {
        "name": r.get("n"), "shortName": r.get("c"), "inn": r.get("i"), "kpp": r.get("p"), "ogrn": r.get("o"),
        "type": "ИП" if r.get("k") == "fl" else "организация", "head": r.get("g"), "registered": r.get("r"),
        "region": r.get("rn"), "terminated": r.get("e"),
    }.items() if v} for r in res["rows"] if r.get("i") == inn]


@mcp.prompt(title="Выставить счёт")
def elba_invoice(client: str, work: str, amount: str) -> str:
    """Порядок выставления счёта клиенту со ссылкой и черновиком письма."""
    return f"""Выстави счёт в Контур.Эльбе. Клиент: {client}. Работы: {work}. Сумма: {amount}.

1. Найди клиента: elba_find_contractor по ИНН, иначе по названию; несколько совпадений — спроси, какой.
   Клиента нет — elba_lookup_inn по ИНН, покажи реквизиты и после подтверждения elba_create_contractor;
   terminated в ответе — деятельность прекращена: счёт не выставляй, скажи об этом.
2. Шаблон — elba_templates (там же теги шаблона и их default); неясно, какой подходит, — спроси.
3. До создания покажи клиента, позиции, сумму, НДС (ставка; в том числе или сверху цены), дату, шаблон и значения
   его тегов (если есть) и дождись подтверждения.
4. elba_create_bill с project (сайт или проект клиента) и всеми подтверждёнными тегами в placeholders — явно,
   не полагаясь на default; сверь номер, total и placeholders в ответе с подтверждённым.
5. elba_document_link — ссылка для клиента.
6. Письмо со ссылкой — только черновиком, если есть почтовый инструмент; сам не отправляй.
   Адрес — из elba_get_contractor."""


@mcp.prompt(title="Закрыть работы по счёту")
def elba_close_work(bill: str, document: str = "акт") -> str:
    """Акт или УПД по выставленному счёту и ссылка для клиента."""
    return f"""Закрой работы по счёту {bill} документом: {document}.

1. Найди счёт: elba_get_bill по номеру или id; несколько счетов с этим номером — спроси, какой;
   нет в журнале — спроси id и добавь elba_track_bill.
2. elba_get_bill: отменён (rejected) — остановись, документ не делай; не оплачен — предупреди об этом.
3. До создания покажи клиента, позиции, сумму, основание (счёт № от), дату документа (по умолчанию сегодня),
   шаблон и значения его тегов (если есть, default — в elba_templates) и дождись подтверждения — всегда,
   даже если счёт оплачен.
4. Акт — elba_act_from_bill (подтверждённые теги — явно в placeholders), УПД — elba_upd_from_bill.
   Позиции отличаются от счёта — elba_create_act / elba_create_upd с bill_id этого счёта. Уже создан — второй не делай, скажи об этом.
5. elba_document_link на новый документ.
6. Письмо со ссылкой — только черновиком, сам не отправляй. Адрес — из elba_get_contractor
   (elba_find_contractor контактов не отдаёт)."""


@mcp.prompt(title="Напомнить должникам")
def elba_remind_debtors(min_days: int = 7) -> str:
    """Черновики напоминаний по неоплаченным счетам."""
    return f"""Подготовь напоминания по неоплаченным счетам старше {min_days} дн.

1. elba_payment_news — что оплачено с прошлой проверки; elba_unpaid — кто должен.
2. Для каждого счёта с days ≥ {min_days}: контакт — elba_get_contractor; остаток — total − paid
   (total или paid null — остаток не считай, сверь счёт в Эльбе); ссылка — link из elba_unpaid, если она не снята
   (linkPublished не true — false или null, неизвестно, — спроси, вернуть ли её elba_link_publish); ссылки нет — спроси, создать ли её
   elba_document_link, иначе в письме без ссылки.
3. Вежливый черновик письма: номер и дата счёта, остаток, ссылка на оплату. Только черновики, не отправляй.
4. Итог списком: клиент, счёт, остаток, дней, подготовлен ли черновик."""


def _cli(argv: list[str]) -> None:
    import asyncio
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    usage = "использование: elba-mcp list | elba-mcp call <инструмент> [args.json | '{...}' | -]"
    if argv[0] in ("-h", "--help", "help"):
        print(usage)
        return
    if argv[0] == "list":
        for name, t in tools.items():
            desc = (t.description or "").splitlines()[0]
            print(f"{name} — {desc}")
        return
    if len(argv) < 2 or argv[0] != "call":
        sys.exit(usage)
    name = argv[1]
    fn = globals().get(name)
    if name not in tools or not callable(fn):
        sys.exit(f"нет инструмента {name} (список: elba-mcp list)")
    if len(argv) > 3:
        sys.exit(usage)
    args = {}
    if len(argv) == 3:
        src = argv[2]
        try:
            if src == "-":
                raw = sys.stdin.read()
            elif src.lstrip().startswith("{"):
                raw = src
            else:
                raw = Path(src).read_text(encoding="utf-8")
            args = json.loads(raw)
        except (OSError, ValueError) as e:
            sys.exit(f"не удалось прочитать аргументы: {e}")
        if not isinstance(args, dict):
            sys.exit("аргументы должны быть JSON-объектом {...}")
    try:
        inspect.signature(fn).bind(**args)
    except TypeError as e:
        sys.exit(f"неверные аргументы для {name}: {e}")
    try:
        print(json.dumps(fn(**args), ensure_ascii=False, indent=2))
    except ElbaError as e:
        sys.exit(f"ошибка Эльбы: {e}")


def main() -> None:
    if len(sys.argv) > 1:
        _cli(sys.argv[1:])
    else:
        mcp.run()


if __name__ == "__main__":
    main()
