"""Тесты elba_mcp.py на моке API Эльбы. Запуск из корня репозитория:

    uv run pytest -q
"""

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
from datetime import date, timedelta
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parent.parent / "elba_mcp.py"
ITEM = [{"name": "Доработка сайта", "price": 40000}]
TODAY = date.today().isoformat()


def load():
    spec = importlib.util.spec_from_file_location("server", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Fake:
    """API Эльбы в памяти: счета, документы, лента оплат."""

    def __init__(self):
        self.bills, self.posts, self.news, self.contractors, self.n = {}, [], [], [], 0
        self.subscriptions, self.error = 0, RuntimeError  # error — ElbaError модуля, ставит фикстура env
        # GET document-templates/{id} не моделируется: в Эльбе он отвечает 404 на системные шаблоны
        self.templates = {tid: {"id": tid, "name": tid, "documentType": "bill", "withFacture": True,
                                "placeholders": []} for tid in ("T1", "T_EMPTY")}

    def __call__(self, method, path, body=None, query=None, accept=()):
        p = re.sub(r"^/organizations/[^/]+", "", path)
        if method == "GET" and p == "/bank-accounts":
            return 200, {"bankAccounts": [{"id": "ACC", "closed": False}]}
        if method == "GET" and p == "/document-templates":
            tpls = list(self.templates.values())
            return 200, {"documentTemplates": tpls[query["offset"]:query["offset"] + query["limit"]]}
        if method == "POST" and p == "/contractors/search":
            flt = body["filter"]
            matched = [c for c in self.contractors
                       if (not flt.get("inn") or c.get("inn") == flt["inn"])
                       and (not flt.get("kpp") or c.get("kpp") == flt["kpp"])
                       and (not flt.get("name") or flt["name"].lower() in (c.get("name") or "").lower())]
            return 200, {"contractors": matched}
        if method == "POST" and p == "/contractors":
            c = {"id": f"K{len(self.contractors) + 1}", **body}
            self.contractors.append(c)
            return 201, c
        if method == "GET" and p.startswith("/contractors/"):
            cid = p.split("/")[-1]
            for c in self.contractors:
                if c["id"] == cid:
                    return 200, c
            return 200, {"id": cid, "name": f"ООО Клиент {cid}", "shortName": None}
        if method == "POST" and p == "/bills":
            self.n += 1
            bid = f"B{self.n}"
            bill = {
                "id": bid, "number": str(100 + self.n), "date": body["date"] + "T00:00:00",
                "contractorId": body["contractorId"], "bankAccountId": body.get("bankAccountId"),
                "withNDS": body["withNDS"], "status": "notPaid", "sumsWithNds": body.get("sumsWithNDS"), "withDiscount": False,
                "templateId": body.get("templateId"),
                "warehouseItems": [{**r, "sum": r["price"] * r["quantity"], "ndsRate": r.get("ndsRate", "withoutNds")}
                                   for r in body["warehouseItems"]],
            }
            if body.get("placeholderItems"):
                bill["placeholderItems"] = [
                    {"name": x["name"], "formatName": x["name"], "value": x["value"]}
                    for x in body["placeholderItems"]
                ]
            self.bills[bid] = bill
            return 201, {"id": bid}
        if method == "GET" and p.startswith("/bills/"):
            bid = p.split("/")[-1]
            if bid not in self.bills:  # удалён в Эльбе
                if 404 in accept:
                    return 404, {"message": "not found"}
                raise self.error(f"GET {path}: HTTP 404")
            return 200, json.loads(json.dumps(self.bills[bid]))
        if method == "POST" and p in ("/acts", "/universal-transfer-documents"):
            self.posts.append((p, body))
            return 201, {"id": f"D{len(self.posts)}"}
        if method == "POST" and p == "/document-links":
            return 201, {"id": "0123abcd-0000-4000-8000-00000000000" + body["documentId"][-1],
                         "url": "https://elba.example/doc/" + body["documentId"]}
        if method == "PUT" and p.startswith("/document-links/"):
            self.posts.append((p, body))
            return 204, None
        if method == "POST" and p == "/document-news/subscription":
            assert body is None
            self.subscriptions += 1
            return 204, None
        if method == "GET" and p == "/document-news":
            return 200, {"news": [n for n in self.news if n["id"] >= query["offset"]][:query["limit"]]}
        raise AssertionError(f"неожиданный запрос {method} {path}")

    def pay(self, bid, status, paid, total=None):
        if bid in self.bills:
            self.bills[bid]["status"] = status
            total = sum(i["sum"] for i in self.bills[bid]["warehouseItems"])
        self.news.append({"id": len(self.news), "newsType": "billPaymentNews",
                          "newsContent": {"billId": bid, "billStatus": status, "billSum": total,
                                          "relatedPaymentsSum": paid}})

    def add_bill(self, bid, total, status="notPaid", contractor="C9", day="2026-10-20"):
        self.bills[bid] = {"id": bid, "number": bid, "date": day, "contractorId": contractor, "status": status,
                           "warehouseItems": [{"price": total, "quantity": 1, "sum": total}]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ELBA_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ELBA_API_KEY", "test")
    monkeypatch.delenv("ELBA_PLACEHOLDERS", raising=False)
    s = load()
    s.HERE = tmp_path
    s._org = lambda: "ORG"
    f = Fake()
    f.error = s.ElbaError
    s._request = f
    return s, f, tmp_path


def journal(tmp_path, org="ORG"):
    return json.loads((tmp_path / f"journal-{org}.json").read_text(encoding="utf-8"))


def fails(exc_text):
    def raise_(*a, **k):
        raise OSError(exc_text)
    return raise_


# --- HTTP и подстановки ---

class Resp:
    def __init__(self, status, raw):
        self.status, self._raw = status, raw

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def urlopen_seq(s, monkeypatch, *steps):
    it = iter(steps)

    def fake(req, timeout=None):
        step = next(it)
        if isinstance(step, BaseException):
            raise step
        return step
    monkeypatch.setattr(s.urllib.request, "urlopen", fake)


def test_request_errors_become_elba_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("ELBA_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ELBA_API_KEY", "test")
    s = load()
    for err in (urllib.error.URLError("dns"), TimeoutError("t"), Resp(200, b"<html>")):
        urlopen_seq(s, monkeypatch, err)
        with pytest.raises(s.ElbaError) as e:
            s._request("GET", "/x")
        assert "проверьте" not in str(e.value)
    urlopen_seq(s, monkeypatch, TimeoutError("t"))
    with pytest.raises(s.ElbaError, match="документ мог создаться"):
        s._request("POST", "/x", {})
    urlopen_seq(s, monkeypatch, urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(b'{"err":1}')))
    with pytest.raises(s.ElbaError, match="HTTP 400"):
        s._request("POST", "/x", {})


def test_query_is_urlencoded(tmp_path, monkeypatch):
    monkeypatch.setenv("ELBA_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ELBA_API_KEY", "test")
    s = load()
    seen = []

    def fake(req, timeout=None):
        seen.append(req.full_url)
        return Resp(200, b"{}")

    monkeypatch.setattr(s.urllib.request, "urlopen", fake)
    s._request("GET", "/x", query={"name": "ООО «Ромашка» & Ко", "offset": 0, "skip": None})
    assert seen == ["https://elba-api.kontur.ru/v1/x?name=%D0%9E%D0%9E%D0%9E+%C2%AB%D0%A0%D0%BE%D0%BC%D0%B0%D1%88"
                    "%D0%BA%D0%B0%C2%BB+%26+%D0%9A%D0%BE&offset=0"]


def test_bank_account(env):
    s, _, _ = env

    def accounts(lst):
        s._request = lambda *a, **k: (200, {"bankAccounts": lst})

    accounts([{"id": "A1", "closed": False}, {"id": "A2", "closed": True}])
    assert s._bank_account("ORG", None) == "A1"
    accounts([])
    assert s._bank_account("ORG", None) is None
    accounts([{"id": "A1", "closed": False}, {"id": "A2", "closed": False}])
    assert s._bank_account("ORG", "A2") == "A2"
    with pytest.raises(s.ElbaError, match="bank_account_id"):
        s._bank_account("ORG", None)


def test_bill_total_unknown_is_null(env):
    s, _, _ = env
    for items, total in (([{"sum": 100}, {"sum": 250.5}], 350.5), ([{"sum": 100}, {"sum": None}], None),
                         ([{"sum": 100}, {}], None), ([], None), ([{"sum": 0}], 0)):
        s._request = lambda *a, items=items, **k: (200, {"id": "B", "warehouseItems": items})
        bill = s.elba_get_bill("B")
        assert bill["total"] == total
        assert ("totalWarning" in bill) == (total is None)


def test_items_validation_and_nds_required(env):
    s, f, _ = env
    for bad in ([], [{"name": "  ", "price": 10}], [{"name": "x", "price": 0}], [{"name": "x", "price": -5}],
                [{"name": "x", "price": True}], [{"name": "x", "price": float("nan")}],
                [{"name": "x", "price": float("inf")}], [{"name": "x", "price": 10, "quantity": 0}],
                [{"name": "x", "price": 10, "quantity": float("nan")}], [{"name": "x", "price": 10, "unit": ""}],
                [{"name": "x", "price": 10, "unit": 123}], [{"name": "x", "price": 10, "qty": 2}],
                [{"name": "x", "price": 10, "ndsRate": "nds5"}], [{"name": "x", "price": 10, "nds_rate": 0}]):
        with pytest.raises(s.ElbaError):
            s.elba_create_bill("C1", bad)
    # при with_nds=True ставка обязательна (не подставляется nds22), а 0/пустая строка не подменяется общей
    with pytest.raises(s.ElbaError, match="nds_rate"):
        s.elba_create_bill("C1", ITEM, with_nds=True)
    with pytest.raises(s.ElbaError, match="nds_rate"):
        s.elba_create_bill("C1", [{"name": "x", "price": 100, "nds_rate": 0}], with_nds=True, nds_rate="nds20")
    with pytest.raises(s.ElbaError, match="nds_rate"):
        s.elba_create_bill("C1", [{"name": "x", "price": 100, "nds_rate": "   "}], with_nds=True, nds_rate="nds20")
    with pytest.raises(s.ElbaError, match="nds_rate"):
        s.elba_create_act("C1", ITEM, with_nds=True)
    # при with_nds=False ставка nds_rate (кроме withoutNds) запрещена
    with pytest.raises(s.ElbaError, match="with_nds=false"):
        s.elba_create_bill("C1", ITEM, with_nds=False, nds_rate="nds5")
    with pytest.raises(s.ElbaError, match="with_nds=false"):
        s.elba_create_bill("C1", [{"name": "x", "price": 100, "nds_rate": "nds5"}])
    # неизвестный type в УПД
    with pytest.raises(s.ElbaError, match="type"):
        s.elba_create_upd("C1", [{"name": "x", "price": 100, "type": "work"}])
    assert f.bills == {} and f.posts == []

    # валидные варианты с НДС: общая ставка, ставка на каждой позиции, unit=None → «усл.»
    r1 = s.elba_create_bill("C1", [{"name": "Доработка", "price": 40000, "unit": None}], with_nds=True, nds_rate="nds5")
    assert f.bills[r1["id"]]["warehouseItems"][0]["ndsRate"] == "nds5"
    assert f.bills[r1["id"]]["warehouseItems"][0]["unitName"] == "усл."
    # в elba_repeat_bill невалидная nds_rate=0 на позиции не заменяется ставкой образца
    with pytest.raises(s.ElbaError, match="nds_rate"):
        s.elba_repeat_bill(r1["id"], bill_date="2026-12-01", items=[{"name": "x", "price": 100, "nds_rate": 0}])
    r2 = s.elba_create_bill("C2", [{"name": "Услуга", "price": 1000, "nds_rate": "nds10"}], with_nds=True)
    assert f.bills[r2["id"]]["warehouseItems"][0]["ndsRate"] == "nds10"
    s.elba_create_act("C1", ITEM, with_nds=True, nds_rate="nds5")
    assert f.posts[-1][1]["warehouseItems"][0]["ndsRate"] == "nds5"
    s.elba_create_upd("C1", [{"name": "Услуга", "price": 1000, "nds_rate": "nds10"}], with_nds=True)
    assert f.posts[-1][1]["warehouseItems"][0]["ndsRate"] == "nds10"


def test_create_contractor_dedup(env):
    s, f, _ = env
    c1 = s.elba_create_contractor("ООО Ромашка", inn=" 7700000000 ", kpp="770001001")
    assert c1["inn"] == "7700000000" and c1["kpp"] == "770001001"
    # тот же ИНН и КПП — блок
    with pytest.raises(s.ElbaError, match="уже есть"):
        s.elba_create_contractor("ООО Ромашка", inn="7700000000", kpp="770001001")
    # тот же ИНН без КПП — тоже блок
    with pytest.raises(s.ElbaError, match="allow_duplicate"):
        s.elba_create_contractor("ООО Ромашка", inn="7700000000")
    assert len(f.contractors) == 1
    # филиал с другим КПП — создаётся
    c2 = s.elba_create_contractor("ООО Ромашка (филиал)", inn="7700000000", kpp="770002001")
    assert c2["kpp"] == "770002001"
    # существующий контрагент без КПП — дубль при попытке создать с тем же ИНН и КПП
    s.elba_create_contractor("ООО Лютик", inn="7700000002")
    with pytest.raises(s.ElbaError, match="уже есть"):
        s.elba_create_contractor("ООО Лютик", inn="7700000002", kpp="770001001")
    # allow_duplicate=True — создаётся
    s.elba_create_contractor("ООО Ромашка", inn="7700000000", kpp="770001001", allow_duplicate=True)
    # пробельные inn/kpp не уходят пустой строкой
    c_blank = s.elba_create_contractor("ИП Без ИНН", inn="   ", kpp="  ")
    assert "inn" not in c_blank and "kpp" not in c_blank
    assert len(f.contractors) == 5


def test_mcp_tools_annotations_schemas_and_instructions(env):
    import asyncio
    s, f, _ = env
    assert s.mcp.instructions and "черновиками" in s.mcp.instructions and "nds_rate" in s.mcp.instructions
    tools = {t.name: t for t in asyncio.run(s.mcp.list_tools())}
    assert len(tools) == 20
    for name, t in tools.items():
        assert t.annotations is not None, f"нет annotations у {name}"
        # удаляет только запись журнала — клиент должен спросить подтверждение
        assert t.annotations.destructive_hint is (name == "elba_untrack_bill")
    read_only = {n for n, t in tools.items() if t.annotations.read_only_hint}
    assert read_only == {
        "elba_organizations", "elba_templates", "elba_find_contractor", "elba_get_contractor",
        "elba_get_bill", "elba_unpaid", "elba_report", "elba_lookup_inn",
    }
    non_ro_idempotent = {n for n, t in tools.items()
                         if not t.annotations.read_only_hint and t.annotations.idempotent_hint}
    assert non_ro_idempotent == {"elba_track_bill", "elba_link_publish", "elba_untrack_bill"}
    assert tools["elba_document_link"].annotations.idempotent_hint is False
    # JSON Schema для items и nds_rate типизирована и запрещает лишние поля
    bill_schema = tools["elba_create_bill"].input_schema
    assert bill_schema["$defs"]["BillItem"]["additionalProperties"] is False
    assert "nds5" in bill_schema["$defs"]["BillItem"]["properties"]["nds_rate"]["enum"]
    upd_schema = tools["elba_create_upd"].input_schema
    assert upd_schema["$defs"]["UpdItem"]["additionalProperties"] is False
    assert set(upd_schema["$defs"]["UpdItem"]["properties"]["type"]["enum"]) == {"service", "product"}
    # реальный MCP-вызов с лишним полем qty отклоняется до входа в инструмент
    with pytest.raises(Exception, match="qty"):
        asyncio.run(s.mcp.call_tool("elba_create_bill", {
            "contractor_id": "C1", "items": [{"name": "x", "price": 100, "qty": 2}],
        }))
    assert f.bills == {}


# --- счёт и журнал ---

def test_bill_goes_to_journal(env):
    s, _, tmp = env
    s.elba_create_bill("C1", ITEM, project="site.ru")
    e = journal(tmp)["bills"]["B1"]
    assert (e["number"], e["project"], e["requested"], e["total"], e["date"]) == ("101", "site.ru", 40000, 40000, TODAY)
    assert e["contractor"] == "ООО Клиент C1"
    s.elba_document_link("B1")
    assert journal(tmp)["bills"]["B1"]["link"].endswith("/B1")


def test_duplicate_bill(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)
    with pytest.raises(s.ElbaError, match="allow_duplicate"):
        s.elba_create_bill("C1", ITEM)
    assert len(f.bills) == 1
    s.elba_create_bill("C1", ITEM, allow_duplicate=True)
    s.elba_create_bill("C1", [{"name": "x", "price": 1000, "quantity": 3}])
    s.elba_create_bill("C2", ITEM)
    s.elba_create_bill("C1", ITEM, bill_date=(date.today() + timedelta(days=10)).isoformat())
    assert len(f.bills) == 5


def test_get_fails_after_post_keeps_id(env):
    s, f, tmp = env

    def flaky(method, path, body=None, query=None):
        if method == "GET" and "/bills/" in path:
            raise s.ElbaError("GET: HTTP 503")
        return f(method, path, body, query)

    s._request = flaky
    r = s.elba_create_bill("C6", ITEM)
    assert r["id"] == "B1" and r["created"] and "не создавайте заново" in r["warning"]
    assert journal(tmp)["bills"]["B1"]["requested"] == 40000


def test_journal_failure_keeps_id(env):
    s, f, tmp = env
    (tmp / "journal-ORG.json").write_text("{}", encoding="utf-8")
    r = s.elba_create_bill("C1", ITEM, allow_duplicate=True)
    assert r["total"] == 40000 and "B1" in journal(tmp)["bills"]

    (tmp / "journal-ORG.json").write_text("[]", encoding="utf-8")
    r = s.elba_create_bill("C2", ITEM, allow_duplicate=True)
    assert r["id"] == "B2" and "journalWarning" in r
    with pytest.raises(s.ElbaError, match="повреждён"):  # проверка дублей невозможна, POST не уходит
        s.elba_create_bill("C3", ITEM)
    (tmp / "journal-ORG.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(s.ElbaError, match="повреждён"):
        s.elba_create_bill("C3", ITEM)
    assert len(f.bills) == 2

    (tmp / "journal-ORG.json").write_text("{}", encoding="utf-8")
    s._track = fails("диск")
    r = s.elba_create_bill("C4", ITEM)
    assert r["id"] == "B3" and "journalWarning" in r


def test_journal_write_is_fsynced(env, monkeypatch):
    s, _, tmp = env
    synced = []
    real = os.fsync
    monkeypatch.setattr(s.os, "fsync", lambda fd: (synced.append(fd), real(fd)))
    s.elba_create_bill("C1", ITEM)
    assert synced and "B1" in journal(tmp)["bills"]


def test_untrack_deleted_bill(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    s.elba_create_bill("C2", ITEM)
    # счёт есть в Эльбе — без force не убирается
    with pytest.raises(s.ElbaError, match="force=true"):
        s.elba_untrack_bill("B1")
    del f.bills["B2"]  # удалён в вебе
    r = s.elba_unpaid()
    assert r["debt"] is None and r["errors"][0]["id"] == "B2" and "elba_untrack_bill" in r["errors"][0]["hint"]
    r = s.elba_untrack_bill("B2")
    assert r["removed"] and r["deletedInElba"] and "B2" not in journal(tmp)["bills"]
    assert s.elba_unpaid()["debt"] == 40000
    with pytest.raises(s.ElbaError, match="нет в журнале"):
        s.elba_untrack_bill("B2")
    r = s.elba_untrack_bill("B1", force=True)
    assert r["removed"] and not r["deletedInElba"] and journal(tmp)["bills"] == {}


def test_payment_news_subscribes_once(env):
    s, f, _ = env
    assert s.elba_payment_news()["initialized"] and f.subscriptions == 1
    s.elba_payment_news()
    assert f.subscriptions == 1


def test_payment_news_subscription_failure_keeps_cursor_unset(env, monkeypatch):
    s, f, tmp = env
    real = s._request
    def failing(method, path, *a, **k):
        if path.endswith("/subscription"):
            raise s.ElbaError("POST subscription: HTTP 402")
        return real(method, path, *a, **k)
    s._request = failing
    with pytest.raises(s.ElbaError, match="402"):
        s.elba_payment_news()
    assert not (tmp / "journal-ORG.json").exists() or journal(tmp).get("news_offset") is None
    s._request = real
    assert s.elba_payment_news()["initialized"] and f.subscriptions == 1


def test_bad_dates_rejected_before_post(env):
    import anyio
    s, f, _ = env

    async def call(name, args):
        try:
            await s.mcp.call_tool(name, args)
        except Exception as e:
            return str(e)

    for name, args in (
        ("elba_create_bill", {"contractor_id": "C1", "items": ITEM, "bill_date": "04.12.2026"}),
        ("elba_create_act", {"contractor_id": "C1", "items": ITEM, "act_date": "2026-13-01"}),
        ("elba_create_upd", {"contractor_id": "C1", "items": ITEM, "reason_name": "Счёт", "reason_date": "вчера"}),
        ("elba_report", {"date_from": "2026-1-1"}),
    ):
        msg = anyio.run(call, name, args)
        assert "ГГГГ-ММ-ДД" in msg and "документ мог создаться" not in msg, (name, msg)
    s.elba_create_bill("C1", ITEM)
    with pytest.raises(s.ElbaError, match="act_date"):
        s.elba_act_from_bill("B1", act_date="1.12.2026")
    with pytest.raises(s.ElbaError, match="bill_date"):
        s.elba_repeat_bill("B1", bill_date="2026/12/04")
    assert f.posts == [] and len(f.bills) == 1
    # пробелы вокруг даты не мешают
    assert s.elba_report(date_from=" " + TODAY + " ")["total"]["bills"] == 1


def test_reason_requires_name(env):
    s, f, _ = env
    with pytest.raises(s.ElbaError, match="reason_name"):
        s.elba_create_act("C1", ITEM, reason_number="12", reason_date="2026-12-01")
    with pytest.raises(s.ElbaError, match="reason_name"):
        s.elba_create_upd("C1", ITEM, reason_date="2026-12-01")
    assert f.posts == []
    s.elba_create_act("C1", ITEM, reason_name=" Счёт ", reason_number="12", reason_date="2026-12-01")
    body = f.posts[-1][1]
    assert (body["reasonName"], body["reasonNumber"], body["reasonDate"]) == ("Счёт", "12", "2026-12-01")


def test_contractor_fields_stripped(env):
    s, _, _ = env
    with pytest.raises(s.ElbaError, match="name"):
        s.elba_create_contractor("   ")
    c = s.elba_create_contractor(" ООО Альфа ", inn=" 7700000010 ", contact_name=" Иван ",
                                 contact_email="   ", contact_phone=" ", address="  ")
    assert c["name"] == "ООО Альфа" and c["inn"] == "7700000010" and "address" not in c
    assert c["contacts"] == [{"name": "Иван", "phone": None, "emails": []}]
    c = s.elba_create_contractor("ООО Бета", contact_email="   ")
    assert "contacts" not in c


def test_from_bill_sums_with_nds_only_with_nds(env):
    s, f, _ = env
    f.add_bill("B9", 1000)
    f.bills["B9"].update(withNDS=False, sumsWithNds=True, bankAccountId="ACC")
    f.bills["B9"]["warehouseItems"][0].update(productName="x", unitName="усл.")
    s.elba_act_from_bill("B9")
    assert "sumsWithNDS" not in f.posts[-1][1]


def test_discount_bill_requested_not_recomputed(env):
    s, f, tmp = env
    f.add_bill("B9", 900)
    f.bills["B9"]["withDiscount"] = True
    f.bills["B9"]["warehouseItems"] = [{"price": 1000, "quantity": 1, "discount": 10, "sum": 900}]
    s.elba_track_bill("B9")
    e = journal(tmp)["bills"]["B9"]
    assert e["total"] == 900 and "requested" not in e  # не 1000 без скидки
    # дубль ловится по сумме со скидкой
    with pytest.raises(s.ElbaError, match="похожий счёт"):
        s.elba_create_bill("C9", [{"name": "x", "price": 900}], bill_date="2026-10-21")


# --- акт и УПД ---

def test_act_from_bill(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    a = s.elba_act_from_bill("B1")
    path, body = f.posts[-1]
    assert path == "/acts" and (body["reasonName"], body["reasonNumber"], body["reasonDate"]) == ("Счёт", "101", TODAY)
    assert (body["contractorId"], body["bankAccountId"], body["withNDS"]) == ("C1", "ACC", False)
    assert body["warehouseItems"] == [{"productName": "Доработка сайта", "unitName": "усл.", "quantity": 1,
                                       "price": 40000}]
    assert journal(tmp)["bills"]["B1"]["act"] == a["id"]
    with pytest.raises(s.ElbaError, match="уже создан"):
        s.elba_act_from_bill("B1")
    s.elba_act_from_bill("B1", allow_duplicate=True)
    assert len(f.posts) == 2


def test_upd_from_bill(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    s.elba_upd_from_bill("B1")
    path, body = f.posts[-1]
    assert path == "/universal-transfer-documents" and body["status"] == "status2"
    assert body["warehouseItems"][0]["productType"] == "service" and "ndsRate" not in body["warehouseItems"][0]
    s.elba_create_bill("C3", [{"name": "Лицензия", "price": 5000}], with_nds=True, nds_rate="nds22")
    s.elba_upd_from_bill("B2")
    body = f.posts[-1][1]
    assert body["status"] == "status1" and body["warehouseItems"][0]["ndsRate"] == "nds22"
    assert journal(tmp)["bills"]["B2"]["upd"]


def test_create_upd(env):
    s, f, _ = env
    with pytest.raises(s.ElbaError, match="nds_rate"):
        s.elba_create_upd("C1", ITEM, with_nds=True)
    assert f.posts == []
    s.elba_create_upd("C1", ITEM, with_nds=True, nds_rate="nds5")
    assert f.posts[-1][1]["status"] == "status1" and f.posts[-1][1]["warehouseItems"][0]["ndsRate"] == "nds5"
    s.elba_create_upd("C1", [{"name": "Сервер", "price": 1, "type": "product"}])
    body = f.posts[-1][1]
    assert body["status"] == "status2" and body["warehouseItems"][0]["productType"] == "product"


@pytest.mark.parametrize("kind", ["act", "upd"])
def test_create_closing_doc_linked_to_bill(env, kind):
    """bill_id: свои позиции, но документ отмечен у счёта — с защитами elba_act_from_bill."""
    s, f, tmp = env
    fn = {"act": s.elba_create_act, "upd": s.elba_create_upd}[kind]
    s.elba_create_bill("C1", ITEM)
    f.bills["B1"]["bankAccountId"] = "ACC2"
    other = [{"name": "Этап 1", "price": 15000}]
    a = fn("C1", other, bill_id=" B1 ")
    body = f.posts[-1][1]
    assert a == {"id": "D1", "basedOnBill": "101"} and body["warehouseItems"][0]["price"] == 15000
    assert (body["reasonName"], body["reasonNumber"], body["reasonDate"]) == ("Счёт", "101", TODAY)
    assert body["bankAccountId"] == "ACC2"
    assert journal(tmp)["bills"]["B1"][kind] == "D1"
    assert s.elba_report()["total"]["with" + kind.capitalize()] == 1
    with pytest.raises(s.ElbaError, match="уже создан"):
        fn("C1", other, bill_id="B1")
    assert len(f.posts) == 1
    # явные основание и банковский счёт важнее взятых из счёта
    fn("C1", other, bill_id="B1", allow_duplicate=True, reason_name="Договор", reason_number="7", bank_account_id="ACC3")
    body = f.posts[-1][1]
    assert (body["reasonName"], body["reasonNumber"], body["bankAccountId"]) == ("Договор", "7", "ACC3")
    assert "reasonDate" not in body


@pytest.mark.parametrize("kind", ["act", "upd"])
def test_create_closing_doc_rejects_wrong_bill(env, kind):
    s, f, tmp = env
    fn = {"act": s.elba_create_act, "upd": s.elba_create_upd}[kind]
    s.elba_create_bill("C1", ITEM)
    with pytest.raises(s.ElbaError, match="другой контрагент"):
        fn("C2", ITEM, bill_id="B1")
    with pytest.raises(s.ElbaError, match="без НДС"):
        fn("C1", ITEM, with_nds=True, nds_rate="nds5", bill_id="B1")
    f.bills["B1"]["status"] = "rejected"
    with pytest.raises(s.ElbaError, match="отменён"):
        fn("C1", ITEM, bill_id="B1")
    s.elba_create_bill("C3", ITEM, with_nds=True, nds_rate="nds5")
    with pytest.raises(s.ElbaError, match="с НДС"):
        fn("C3", ITEM, bill_id="B2")
    with pytest.raises(s.ElbaError, match="сверху цены"):
        fn("C3", ITEM, with_nds=True, nds_rate="nds5", sums_with_nds=True, bill_id="B2")
    with pytest.raises(s.ElbaError, match="nds20"):
        fn("C3", ITEM, with_nds=True, nds_rate="nds20", bill_id="B2")
    s.elba_create_bill("C4", ITEM, with_nds=True, nds_rate="nds20", sums_with_nds=True)
    with pytest.raises(s.ElbaError, match="в том числе"):
        fn("C4", ITEM, with_nds=True, nds_rate="nds20", bill_id="B3")
    for empty in ("", "  "):
        with pytest.raises(s.ElbaError, match="bill_id"):
            fn("C1", ITEM, bill_id=empty)
    assert f.posts == [] and not any(e.get(kind) for e in journal(tmp)["bills"].values())
    fn("C4", ITEM, with_nds=True, nds_rate="nds20", sums_with_nds=True, bill_id="B3")
    assert journal(tmp)["bills"]["B3"][kind] == "D1"
    f.posts.clear()
    s.elba_untrack_bill("B3", force=True)
    fn("C1", ITEM)  # без bill_id — как раньше: журнал не трогается
    assert len(f.posts) == 1 and not any(e.get(kind) for e in journal(tmp)["bills"].values())


@pytest.mark.parametrize("kind", ["act", "upd"])
def test_closing_doc_duplicate_by_real_id_and_archive(env, monkeypatch, kind):
    """Дубль ищется по id из ответа Эльбы и в архиве убранных счетов: иначе id первого документа затёрся бы."""
    s, f, _ = env
    create = {"act": s.elba_create_act, "upd": s.elba_create_upd}[kind]
    from_bill = {"act": s.elba_act_from_bill, "upd": s.elba_upd_from_bill}[kind]
    s.elba_create_bill("C1", ITEM)
    create("C1", ITEM, bill_id="B1")
    api = s._request
    monkeypatch.setattr(s, "_request", lambda m, p, *a, **k: api(m, p.replace("/bills/b1", "/bills/B1"), *a, **k))
    for step in ("регистр", "архив"):
        for call in (lambda: create("C1", ITEM, bill_id="b1"), lambda: from_bill("b1")):
            with pytest.raises(s.ElbaError, match="уже создан"):
                call()
        if step == "регистр":
            s.elba_untrack_bill("B1", force=True)
    for broken in ("строка", "", None):  # повреждённая запись — отказ, а не создание без проверки дубля
        with s._journal() as j:
            j["bills"]["B1"] = broken
        for call in (lambda: create("C1", ITEM, bill_id="B1"), lambda: from_bill("B1")):
            with pytest.raises(s.ElbaError, match="повреждена"):
                call()
    assert len(f.posts) == 1


# --- оплаты ---

def test_payment_news(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM, project="site.ru")
    s.elba_create_bill("C2", ITEM)
    f.pay("OLD", "paid", 999, total=999)
    r = s.elba_payment_news()
    assert r["initialized"] and r["skipped"] == 1 and journal(tmp)["news_offset"] == 1

    f.pay("B1", "paid", 40000)
    f.pay("B2", "partiallyPaid", 15000)
    f.add_bill("X2", 500, status="paid")
    f.pay("X2", "paid", 500)
    r = s.elba_payment_news()["payments"]
    assert [p["billId"] for p in r] == ["B1", "B2", "X2"]
    assert r[0]["project"] == "site.ru" and r[1]["paid"] == 15000
    assert r[2]["inJournal"] is False and r[2]["number"] == "X2" and "X2" not in journal(tmp)["bills"]
    assert journal(tmp)["bills"]["B1"]["status"] == "paid"
    assert s.elba_payment_news() == {"payments": []}


def test_payment_news_survives_enrichment_failure(env):
    s, f, _ = env
    s.elba_payment_news()
    f.pay("Z1", "paid", 10, total=10)

    def null_bill(method, path, body=None, query=None):
        if method == "GET" and path.endswith("/bills/Z1"):
            return 200, None
        return f(method, path, body, query)

    s._request = null_bill
    assert [p["billId"] for p in s.elba_payment_news()["payments"]] == ["Z1"]
    assert s.elba_payment_news() == {"payments": []}


def test_unpaid_debt(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)
    s.elba_create_bill("C2", ITEM)
    s.elba_create_bill("C3", [{"name": "x", "price": 5000}])
    f.pay("B1", "paid", 40000)
    f.pay("B2", "partiallyPaid", 15000)
    u = s.elba_unpaid()
    rows = {b["id"]: b for b in u["bills"]}
    assert set(rows) == {"B2", "B3"} and rows["B2"]["paid"] == 15000 and rows["B3"]["paid"] == 0
    assert u["debt"] == 25000 + 5000 and u["errors"] == [] and rows["B3"]["days"] == 0


def test_unpaid_partial_without_news_is_unknown(env):
    s, f, _ = env
    f.add_bill("Y1", 1000, status="partiallyPaid")
    s.elba_track_bill("Y1")
    assert s.elba_unpaid()["debt"] is None
    f.pay("Y1", "partiallyPaid", 400)
    assert s.elba_unpaid()["debt"] == 600


def test_unpaid_rechecks_paid_and_rejected(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)
    f.pay("B1", "paid", 40000)
    assert s.elba_unpaid()["bills"] == []
    f.pay("B1", "notPaid", 0)  # платёж отвязали — лента расходится с журналом
    assert [b["id"] for b in s.elba_unpaid()["bills"]] == ["B1"]

    s.elba_create_bill("C2", ITEM)  # по B2 новостей нет
    f.bills["B2"]["status"] = "rejected"
    s.elba_get_bill("B2")
    f.bills["B2"]["status"] = "notPaid"  # восстановлен без новости — виден только при recheck_all
    assert [b["id"] for b in s.elba_unpaid()["bills"]] == ["B1"]
    assert [b["id"] for b in s.elba_unpaid(recheck_all=True)["bills"]] == ["B1", "B2"]


def test_unpaid_unknown_sum_not_hidden_by_old(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    f.bills["B1"]["warehouseItems"][0]["sum"] = None
    assert s.elba_unpaid()["debt"] is None and journal(tmp)["bills"]["B1"]["total"] is None


def test_unpaid_uses_fresh_bill(env, monkeypatch):
    s, f, tmp = env
    s.elba_create_bill("C1", [{"name": "x", "price": 5000}])
    f.bills["B1"]["warehouseItems"][0].update(price=7000, sum=7000)
    f.bills["B1"].update(number="555", date="2026-10-25T00:00:00")
    monkeypatch.setattr(s, "_write_json", fails("диск"))  # запись журнала не проходит
    b = s.elba_unpaid()["bills"][0]
    assert (b["total"], b["number"], b["date"]) == (7000, "555", "2026-10-25")
    assert journal(tmp)["bills"]["B1"]["total"] == 5000


def test_journal_readonly_and_incremental_payments(env, monkeypatch):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    f.pay("B1", "paid", 40000)

    offsets, writes = [], 0
    orig_req, orig_write = s._request, s._write_json

    def spy_req(method, path, body=None, query=None):
        if path.endswith("/document-news"):
            offsets.append(query["offset"])
        return orig_req(method, path, body, query)

    def spy_write(path, data):
        nonlocal writes
        writes += 1
        return orig_write(path, data)

    s._request = spy_req
    monkeypatch.setattr(s, "_write_json", spy_write)

    assert s.elba_unpaid()["bills"] == []
    assert offsets == [0]
    assert journal(tmp)["payments_offset"] == 1

    # повторные чтения без новых оплат не перезаписывают журнал и дочитывают с payments_offset=1
    writes = 0
    assert s._tracked("B1")["status"] == "paid"
    assert s.elba_unpaid()["bills"] == []
    assert s.elba_report()["total"]["paid"] == 40000
    assert writes == 0
    assert offsets == [0, 1, 1]

    # новая оплата дочитывается инкрементально, не мешая elba_payment_news
    s.elba_create_bill("C2", [{"name": "y", "price": 1000}])
    f.pay("B2", "partiallyPaid", 400)
    assert s.elba_unpaid()["debt"] == 600
    assert offsets[-1] == 1 and journal(tmp)["payments_offset"] == 2
    assert journal(tmp)["news_offset"] is None  # пользовательский курсор не сдвинут


def test_contractor_name_fetched_outside_journal_lock(env, monkeypatch):
    s, _, _ = env
    in_lock = False
    orig_locked = s._locked

    def spy_locked(name, shared=False):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            nonlocal in_lock
            with orig_locked(name, shared=shared):
                if name == "journal.lock":
                    in_lock = True
                try:
                    yield
                finally:
                    if name == "journal.lock":
                        in_lock = False
        return cm()

    seen_in_lock = []
    orig_req = s._request

    def spy_req(method, path, body=None, query=None):
        if "/contractors/" in path:
            seen_in_lock.append(in_lock)
        return orig_req(method, path, body, query)

    monkeypatch.setattr(s, "_locked", spy_locked)
    s._request = spy_req
    s.elba_create_bill("C1", ITEM)
    assert seen_in_lock == [False]


def test_unpaid_batch_refresh_single_write_and_errors(env, monkeypatch):
    s, _, _ = env
    for i in range(1, 6):
        s.elba_create_bill(f"C{i}", [{"name": f"Услуга {i}", "price": i * 1000}])

    orig_req, orig_write = s._request, s._write_json
    writes = 0

    def flaky(method, path, body=None, query=None):
        if method == "GET" and path.endswith("/bills/B3"):
            raise s.ElbaError("HTTP 503")
        return orig_req(method, path, body, query)

    def spy_write(path, data):
        nonlocal writes
        writes += 1
        return orig_write(path, data)

    s._request = flaky
    monkeypatch.setattr(s, "_write_json", spy_write)
    u = s.elba_unpaid()
    assert len(u["bills"]) == 5 and len(u["errors"]) == 1 and u["errors"][0]["id"] == "B3"
    assert u["debt"] is None
    assert writes == 1  # все 4 успешно перечитанных счёта записаны одним заходом


def test_posix_journal_permissions(env):
    s, _, tmp = env
    if os.name != "posix":
        pytest.skip("POSIX only")
    s.elba_create_bill("C1", ITEM)
    assert (tmp.stat().st_mode & 0o777) == 0o700
    assert ((tmp / "journal-ORG.json").stat().st_mode & 0o777) == 0o600


def test_refresh_syncs_requisites_and_duplicate_sum(env):
    s, f, tmp = env
    s.elba_create_bill("C1", [{"name": "x", "price": 5000}])
    f.bills["B1"].update(number="555", contractorId="C55")
    f.bills["B1"]["warehouseItems"][0].update(price=8000, sum=8000)
    s.elba_track_bill("B1")
    e = journal(tmp)["bills"]["B1"]
    assert (e["number"], e["contractorId"], e["contractor"], e["total"], e["requested"]) == \
        ("555", "C55", "ООО Клиент C55", 8000, 8000)
    with pytest.raises(s.ElbaError, match="allow_duplicate"):
        s.elba_create_bill("C55", [{"name": "x", "price": 8000}])
    s.elba_create_bill("C55", [{"name": "x", "price": 5000}])


def test_contractor_change_drops_old_name(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)

    def no_contractor(method, path, body=None, query=None):
        if "/contractors/" in path:
            raise s.ElbaError("HTTP 500")
        return f(method, path, body, query)

    s._request = no_contractor
    f.bills["B1"]["contractorId"] = "C66"
    t = s.elba_track_bill("B1")
    assert t["contractorId"] == "C66" and "contractor" not in t


def test_organizations_have_separate_journals(env):
    s, _, tmp = env
    s.elba_create_bill("C1", ITEM)
    s.elba_payment_news()
    s._org = lambda: "ORG2"
    assert s.elba_unpaid() == {"bills": [], "debt": 0, "errors": []}
    assert s.elba_payment_news()["initialized"]
    assert "B1" in journal(tmp)["bills"] and journal(tmp, "ORG2")["bills"] == {}


# --- параллельная работа ---

def test_race_creates_one_document(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)

    def slow(method, path, body=None, query=None):
        if method == "POST":
            time.sleep(0.3)
        return f(method, path, body, query)

    s._request = slow

    def run(fn, out):
        try:
            out.append(fn())
        except s.ElbaError as e:
            out.append(str(e))

    for fn, created in ((lambda: s.elba_act_from_bill("B1"), lambda: len(f.posts)),
                        (lambda: s.elba_create_bill("C77", ITEM), lambda: len(f.bills) - 1)):
        out = []
        ts = [threading.Thread(target=run, args=(fn, out)) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert created() == 1 and sum(isinstance(r, str) for r in out) == 1


def test_parallel_processes_keep_all_entries(env):
    _, _, tmp = env
    worker = tmp / "worker.py"
    worker.write_text(
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('server', {str(SERVER)!r})\n"
        "s = importlib.util.module_from_spec(spec); spec.loader.exec_module(s)\n"
        "for i in range(50):\n"
        "    s._track({'id': f'P{sys.argv[1]}-{i}', 'number': str(i), 'date': '2026-10-01'})\n",
        encoding="utf-8",
    )
    env = {**os.environ, "ELBA_STATE_DIR": str(tmp), "ELBA_API_KEY": "test", "ELBA_ORG_ID": "ORG"}
    procs = [subprocess.Popen([sys.executable, "-I", str(worker), str(k)], env=env) for k in range(4)]
    assert all(p.wait() == 0 for p in procs)
    assert len(journal(tmp)["bills"]) == 200


def test_no_lock_refuses(env):
    s, f, _ = env
    s.fcntl, s.msvcrt = None, None
    with pytest.raises(s.ElbaError, match="fcntl"):
        s.elba_create_bill("C1", ITEM)
    assert f.bills == {}


class FakeMsvcrt:
    """msvcrt.locking в памяти: блокировка байта на файл (по inode), чужой дескриптор получает OSError."""
    LK_UNLCK, LK_NBLCK = 0, 2

    def __init__(self):
        self.held, self.guard = {}, threading.Lock()

    def locking(self, fd, mode, nbytes):
        key = os.fstat(fd).st_ino
        with self.guard:
            if mode == self.LK_UNLCK:
                assert self.held.pop(key) == fd
            elif key in self.held:
                raise OSError("locked")
            else:
                self.held[key] = fd


def test_windows_lock_serializes(env):
    s, f, _ = env
    s.fcntl, s.msvcrt = None, FakeMsvcrt()
    s.elba_create_bill("C1", ITEM)

    def slow(method, path, body=None, query=None):
        if method == "POST":
            time.sleep(0.3)
        return f(method, path, body, query)

    s._request = slow
    out = []

    def act():
        try:
            out.append(s.elba_act_from_bill("B1"))
        except s.ElbaError as e:
            out.append(str(e))

    ts = [threading.Thread(target=act) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(f.posts) == 1 and sum(isinstance(r, str) for r in out) == 1
    assert s.msvcrt.held == {}  # все блокировки сняты


# --- отчёт, ссылки, повтор счёта, ФНС, промпты ---

def test_report(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM, project="a.ru", bill_date="2026-01-10")
    s.elba_create_bill("C1", [{"name": "x", "price": 1000}], project="a.ru", bill_date="2026-02-10")
    s.elba_create_bill("C2", [{"name": "y", "price": 500}], project="b.ru", bill_date="2026-02-11")
    s.elba_create_bill("C3", [{"name": "z", "price": 300}], bill_date="2026-03-01")
    f.pay("B1", "paid", 40000)
    f.pay("B2", "partiallyPaid", 400)
    s.elba_payment_news()  # инициализация — статусы из ленты попадают в журнал
    s.elba_act_from_bill("B1")
    f.bills["B4"]["status"] = "rejected"
    s.elba_get_bill("B4")

    r = s.elba_report()
    assert r["total"] == {"bills": 3, "billed": 41500, "paid": 40400, "unpaid": 1100, "withAct": 1, "withUpd": 0}
    groups = {g["project"]: g for g in r["byProject"]}
    assert set(groups) == {"a.ru", "b.ru"} and groups["a.ru"]["billed"] == 41000 and groups["b.ru"]["paid"] == 0
    assert [b["number"] for b in r["bills"]] == ["101", "102", "103"]
    assert s.elba_report(project="a.ru")["total"]["bills"] == 2
    assert s.elba_report(contractor_id="C2")["total"]["billed"] == 500
    assert s.elba_report(date_from="2026-02-01", date_to="2026-02-10")["total"]["bills"] == 1

    f.add_bill("Y1", 1000, status="partiallyPaid")  # частичная оплата без новости — оплачено неизвестно
    s.elba_track_bill("Y1")
    t = s.elba_report()["total"]
    assert t["paid"] is None and t["unpaid"] is None and t["billed"] == 42500


def test_report_reconciles_with_feed(env):
    s, f, _ = env
    s.elba_create_bill("C1", [{"name": "x", "price": 1000}])
    f.pay("B1", "paid", 1000)  # оплачен, но payment_news и unpaid ещё не вызывали
    assert s.elba_report()["total"]["paid"] == 1000
    f.pay("B1", "notPaid", 0)  # платёж отвязали
    assert s.elba_report()["total"]["unpaid"] == 1000

    def down(method, path, body=None, query=None):
        if method == "GET" and "/bills/" in path:
            raise s.ElbaError("HTTP 503")
        return f(method, path, body, query)

    f.pay("B1", "paid", 1000)
    s._request = down
    r = s.elba_report()
    assert r["total"]["paid"] is None and r["errors"][0]["id"] == "B1"


def test_report_edge_cases(env):
    s, f, _ = env
    # сумму счёта увеличили, статус тот же — перечитать и показать долг
    s.elba_create_bill("C1", [{"name": "x", "price": 1000}])
    f.pay("B1", "partiallyPaid", 500)
    s.elba_payment_news()
    f.bills["B1"]["warehouseItems"][0].update(price=2000, sum=2000)
    f.pay("B1", "partiallyPaid", 1000)
    assert s.elba_report()["total"] == {"bills": 1, "billed": 2000, "paid": 1000, "unpaid": 1000,
                                        "withAct": 0, "withUpd": 0}
    # переплата видна
    f.pay("B1", "paid", 2500)
    assert s.elba_report()["total"]["paid"] == 2500
    # клиент сменился — фильтр по новому клиенту находит счёт с первого вызова
    f.bills["B1"]["contractorId"] = "C9"
    f.pay("B1", "partiallyPaid", 100)
    assert s.elba_report(contractor_id="C9")["total"]["bills"] == 1

    # «отменён» в журнале, лента говорит «не оплачен», GET недоступен — долг неизвестен, а не 0
    s.elba_create_bill("C2", [{"name": "y", "price": 300}])
    f.bills["B2"]["status"] = "rejected"
    s.elba_get_bill("B2")

    def down(method, path, body=None, query=None):
        if method == "GET" and "/bills/" in path:
            raise s.ElbaError("HTTP 503")
        return f(method, path, body, query)

    f.pay("B2", "notPaid", 0)
    s._request = down
    r = s.elba_report(contractor_id="C2")
    assert r["total"]["bills"] == 1 and r["total"]["unpaid"] is None and r["errors"]
    assert r["total"]["billed"] is None  # сумма устаревшей строки могла измениться — не в итог


def test_report_no_project_group_is_separate(env):
    s, _, _ = env
    s.elba_create_bill("C1", [{"name": "x", "price": 1000}])
    s.elba_create_bill("C2", [{"name": "y", "price": 2000}], project="без проекта")
    groups = s.elba_report()["byProject"]
    assert [(g["project"], g["billed"]) for g in groups] == [("без проекта", 2000), (None, 1000)]


def test_link_publish(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    link = s.elba_document_link("B1")
    assert journal(tmp)["bills"]["B1"]["linkId"] == link["id"]
    r = s.elba_link_publish("B1")
    assert r == {"linkId": link["id"], "published": False}
    assert f.posts[-1] == (f"/document-links/{link['id']}",
                           {"isPublished": False, "withSignatures": True, "isQrCodeEnabled": True})
    assert journal(tmp)["bills"]["B1"]["linkPublished"] is False
    s.elba_link_publish("B1", published=True)
    assert f.posts[-1][1]["isPublished"] is True

    # запись без linkId — id берётся из адреса ссылки
    data = journal(tmp)
    data["bills"]["B1"].pop("linkId")
    data["bills"]["B1"]["link"] = "https://elba.kontur.ru/Documents/0123456789ABCDEF0123456789ABCDEF"
    (tmp / "journal-ORG.json").write_text(json.dumps(data), encoding="utf-8")
    assert s.elba_link_publish("B1")["linkId"] == "01234567-89ab-cdef-0123-456789abcdef"

    s.elba_create_bill("C2", ITEM)
    with pytest.raises(s.ElbaError, match="link_id"):
        s.elba_link_publish("B2")
    assert s._link_id("https://x/Documents/not-an-id") is None


def test_repeat_bill(env):
    s, f, tmp = env
    s.elba_create_bill("C1", [{"name": "Поддержка за октябрь", "price": 5000, "quantity": 2}],
                       project="a.ru", template_id="T1", bill_date="2026-10-01")
    r = s.elba_repeat_bill("B1", bill_date="2026-11-01")
    new = f.bills[r["id"]]
    assert (new["contractorId"], new["templateId"], new["bankAccountId"]) == ("C1", "T1", "ACC")
    assert [(i["productName"], i["quantity"], i["price"]) for i in new["warehouseItems"]] == \
        [("Поддержка за октябрь", 2, 5000)]
    assert journal(tmp)["bills"][r["id"]]["project"] == "a.ru"

    with pytest.raises(s.ElbaError, match="allow_duplicate"):  # тот же месяц повторно — дубль
        s.elba_repeat_bill("B1", bill_date="2026-11-02")
    r = s.elba_repeat_bill("B1", bill_date="2026-11-02", items=[{"name": "Поддержка за ноябрь", "price": 7000}])
    assert f.bills[r["id"]]["warehouseItems"][0]["productName"] == "Поддержка за ноябрь"

    f.bills["B1"].update(withDiscount=True)
    with pytest.raises(s.ElbaError, match="скидка"):
        s.elba_repeat_bill("B1", bill_date="2026-12-01")
    f.bills["B1"].update(withDiscount=False)
    f.bills["B1"]["warehouseItems"][0]["discount"] = 10
    with pytest.raises(s.ElbaError, match="скидка"):
        s.elba_repeat_bill("B1", bill_date="2026-12-01")
    f.bills["B1"]["warehouseItems"][0].update(discount=None, quantity=None)  # количество неизвестно — не 1
    n = len(f.bills)
    with pytest.raises(s.ElbaError, match="items явно"):
        s.elba_repeat_bill("B1", bill_date="2026-12-01")
    assert len(f.bills) == n

    s.elba_create_bill("C5", [{"name": "Лицензия", "price": 100}], with_nds=True, nds_rate="nds22", bill_date="2026-10-01")
    nds_bill = f"B{f.n}"
    r = s.elba_repeat_bill(nds_bill, bill_date="2026-12-01")
    assert f.bills[r["id"]]["withNDS"] is True and f.bills[r["id"]]["warehouseItems"][0]["ndsRate"] == "nds22"
    f.bills[nds_bill]["warehouseItems"][0]["ndsRate"] = "nds5"  # новые позиции без ставки — берётся ставка образца
    r = s.elba_repeat_bill(nds_bill, bill_date="2026-12-10", items=[{"name": "Лицензия, декабрь", "price": 100}])
    assert f.bills[r["id"]]["warehouseItems"][0]["ndsRate"] == "nds5"
    f.bills[nds_bill]["warehouseItems"].append({**f.bills[nds_bill]["warehouseItems"][0], "ndsRate": "nds10"})
    with pytest.raises(s.ElbaError, match="ставки НДС разные"):
        s.elba_repeat_bill(nds_bill, bill_date="2026-12-15", items=[{"name": "z", "price": 1}])
    f.bills[nds_bill]["warehouseItems"].pop()
    f.bills[nds_bill]["warehouseItems"][0].pop("ndsRate")  # ставка неизвестна — не подставлять nds22
    with pytest.raises(s.ElbaError, match="ndsRate"):
        s.elba_repeat_bill(nds_bill, bill_date="2026-12-20", allow_duplicate=True)


def test_lookup_inn(tmp_path, monkeypatch):
    monkeypatch.setenv("ELBA_STATE_DIR", str(tmp_path))
    s = load()
    row = {"n": "ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ \"РОМАШКА\"", "c": "ООО \"РОМАШКА\"", "i": "7700000000",
           "p": "770001001", "o": "1027700000000", "k": "ul", "g": "ДИРЕКТОР: Иванов Иван", "r": "01.02.2003"}
    sent = []

    def answers(*bodies):
        it = iter(bodies)

        def fake(req, timeout=None):
            sent.append((req.get_method(), req.full_url, req.data))
            return Resp(200, json.dumps(next(it)).encode())
        monkeypatch.setattr(s.urllib.request, "urlopen", fake)

    answers({"t": "T1", "captchaRequired": False}, {"rows": [row, {**row, "i": "7700000001"}]})
    r = s.elba_lookup_inn(" 7700000000 ")
    assert r == [{"name": row["n"], "shortName": row["c"], "inn": "7700000000", "kpp": "770001001",
                  "ogrn": "1027700000000", "type": "организация", "head": row["g"], "registered": "01.02.2003"}]
    assert sent[0] == ("POST", "https://egrul.nalog.ru/", b"query=7700000000")
    assert sent[1][1] == "https://egrul.nalog.ru/search-result/T1"

    answers({"t": "T2"}, {"rows": [{**row, "i": "770000000012", "k": "fl", "e": "01.01.2025", "c": ""}]})
    r = s.elba_lookup_inn("770000000012")[0]
    assert r["type"] == "ИП" and r["terminated"] == "01.01.2025" and "shortName" not in r

    answers({"t": "", "captchaRequired": True})
    with pytest.raises(s.ElbaError, match="капчу"):
        s.elba_lookup_inn("7700000000")
    for bad in ("123", "77000000AA"):
        with pytest.raises(s.ElbaError, match="ИНН"):
            s.elba_lookup_inn(bad)


def test_prompts(env):
    import asyncio
    s, _, _ = env
    names = {p.name for p in asyncio.run(s.mcp.list_prompts())}
    assert names == {"elba_invoice", "elba_close_work", "elba_remind_debtors"}
    text = s.elba_invoice("ООО Ромашка", "доработка сайта", "40 000")
    assert "ООО Ромашка" in text and "elba_create_bill" in text and "не отправляй" in text
    close = s.elba_close_work("114")
    assert "elba_act_from_bill" in close and "даже если счёт оплачен" in close and "elba_get_bill по номеру" in close
    assert "elba_get_contractor" in close and "terminated" in text
    assert "14" in s.elba_remind_debtors(14)


def test_report_filter_number_and_status(env):
    s, f, _ = env
    s.elba_create_bill("C1", [{"name": "a", "price": 1000}])
    s.elba_create_bill("C2", [{"name": "b", "price": 2000}])
    s.elba_create_bill("C3", [{"name": "c", "price": 3000}])
    f.pay("B1", "paid", 1000)
    f.bills["B3"]["status"] = "rejected"
    s.elba_get_bill("B3")

    r_num = s.elba_report(number=" 102 ")
    assert [b["id"] for b in r_num["bills"]] == ["B2"] and r_num["total"]["billed"] == 2000
    assert [b["id"] for b in s.elba_report(status="paid")["bills"]] == ["B1"]
    assert [b["id"] for b in s.elba_report(status="notPaid")["bills"]] == ["B2"]
    assert [b["id"] for b in s.elba_report(status="rejected")["bills"]] == ["B3"]
    assert [b["id"] for b in s.elba_report()["bills"]] == ["B1", "B2"]


def test_act_and_upd_links_in_journal(env, monkeypatch):
    s, _, tmp = env
    s.elba_create_bill("C1", ITEM)
    act = s.elba_act_from_bill("B1")
    upd = s.elba_upd_from_bill("B1")

    act_link = s.elba_document_link(act["id"])
    upd_link = s.elba_document_link(upd["id"])
    e = journal(tmp)["bills"]["B1"]
    assert e["actLink"] == act_link["url"] and e["actLinkId"] == act_link["id"] and e["actLinkPublished"] is True
    assert e["updLink"] == upd_link["url"] and e["updLinkId"] == upd_link["id"] and e["updLinkPublished"] is True

    # снятие и возврат публикации для акта и УПД работают по document_id без link_id
    r_act = s.elba_link_publish(act["id"])
    assert r_act == {"linkId": act_link["id"], "published": False}
    assert journal(tmp)["bills"]["B1"]["actLinkPublished"] is False
    r_upd = s.elba_link_publish(upd["id"], published=False)
    assert r_upd == {"linkId": upd_link["id"], "published": False}
    assert journal(tmp)["bills"]["B1"]["updLinkPublished"] is False

    # документ не из журнала не вызывает перезапись журнала
    writes = 0
    orig_write = s._write_json

    def spy_write(path, data):
        nonlocal writes
        writes += 1
        return orig_write(path, data)

    monkeypatch.setattr(s, "_write_json", spy_write)
    s.elba_document_link("UNKNOWN9")
    assert writes == 0


def test_second_act_drops_link_of_first(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    first = s.elba_act_from_bill("B1")
    s.elba_document_link(first["id"])
    assert journal(tmp)["bills"]["B1"]["actLinkId"]
    second = s.elba_act_from_bill("B1", allow_duplicate=True)
    e = journal(tmp)["bills"]["B1"]
    assert e["act"] == second["id"] and not any(k.startswith("actLink") for k in e)
    puts = len(f.posts)
    with pytest.raises(s.ElbaError, match="не знаю id ссылки"):  # ссылку первого акта не трогаем
        s.elba_link_publish(second["id"])
    assert len(f.posts) == puts


def test_link_qr_only_for_bills_and_existing_link(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    act = s.elba_act_from_bill("B1")
    sent = []
    real = f.__call__

    def spy(method, path, body=None, query=None, accept=()):
        if method in ("POST", "PUT") and "/document-links" in path:
            sent.append((method, body))
        return real(method, path, body, query, accept)

    s._request = spy
    s.elba_document_link("B1")
    s.elba_document_link(act["id"])
    assert [b["isQrCodeEnabled"] for _, b in sent] == [True, False]
    # документ не из журнала: тип узнаётся у Эльбы (404 на bills — не счёт)
    f.add_bill("B9", 500)
    s.elba_document_link("B9")
    s.elba_document_link("D77")
    assert [b["isQrCodeEnabled"] for _, b in sent[2:]] == [True, False]
    # снятие с публикации: QR по типу документа, явный qr_payment сильнее
    s.elba_link_publish(act["id"])
    s.elba_link_publish("B1", qr_payment=False)
    assert [b["isQrCodeEnabled"] for _, b in sent[4:]] == [False, False]
    s.elba_link_publish(link_id=journal(tmp)["bills"]["B1"]["linkId"], published=True)
    assert sent[-1][1]["isQrCodeEnabled"] is True
    with pytest.raises(s.ElbaError, match="qr_payment"):
        s.elba_link_publish(link_id="L-unknown", published=True)
    s.elba_link_publish(link_id="L-unknown")  # снять можно и без журнала: QR выключен
    assert sent[-1] == ("PUT", {"isPublished": False, "withSignatures": True, "isQrCodeEnabled": False})

    # ссылка уже есть: 409 с id — дочитываем адрес, а не падаем
    def conflict(method, path, body=None, query=None, accept=()):
        if method == "POST" and path.endswith("/document-links"):
            assert 409 in accept
            return 409, {"id": "L-OLD"}
        if method == "GET" and path.endswith("/document-links/L-OLD"):
            return 200, {"url": "https://elba.example/doc/old"}
        return real(method, path, body, query, accept)

    s._request = conflict
    r = s.elba_document_link("B1")
    assert r["existing"] and r["id"] == "L-OLD" and r["url"].endswith("/old") and "elba_link_publish" in r["warning"]
    e = journal(tmp)["bills"]["B1"]
    assert e["linkId"] == "L-OLD" and e["link"].endswith("/old") and e["linkPublished"] is None  # неизвестно


def test_get_bill_by_number(env, monkeypatch):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)  # №101
    s.elba_create_bill("C2", [{"name": "x", "price": 5}])  # №102
    r = s.elba_get_bill(" 101 ")
    assert r["id"] == "B1"
    assert r["webEditUrl"].endswith("EditDocument?id=B1&type=Bill") and "scope" not in r["webEditUrl"]
    assert "webEditUrl" not in journal(tmp)["bills"]["B1"]
    # тот же номер у двух счетов (новый год) — список, а не выбор
    f.bills["B2"]["number"] = "101"
    s.elba_get_bill("B2")
    with pytest.raises(s.ElbaError, match="счетов с номером 101 в журнале 2") as e:
        s.elba_get_bill("101")
    assert "'B1'" in str(e.value) and "'B2'" in str(e.value)
    # номера нет в журнале — подсказка про elba_track_bill
    with pytest.raises(s.ElbaError, match="elba_track_bill"):
        s.elba_get_bill("555")
    # UUID ищется как id, без подсказки про номер
    uid = "1234abcd-0000-4000-8000-000000000000"
    with pytest.raises(s.ElbaError) as e:
        s.elba_get_bill(uid)
    assert "elba_track_bill" not in str(e.value)


def test_link_written_to_slot_found_after_post(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    first = s.elba_act_from_bill("B1")
    real = f.__call__

    def racing(method, path, body=None, query=None, accept=()):
        res = real(method, path, body, query, accept)
        if method == "POST" and path.endswith("/document-links"):
            with s._journal() as j:  # другая сессия успела создать второй акт
                j["bills"]["B1"]["act"] = "D-NEW"
        return res

    s._request = racing
    s.elba_document_link(first["id"])
    e = journal(tmp)["bills"]["B1"]
    assert e["act"] == "D-NEW" and not any(k.startswith("actLink") for k in e)


def test_get_bill_by_stale_number(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)  # №101
    f.bills["B1"]["number"] = "201"  # перенумеровали в Эльбе
    with pytest.raises(s.ElbaError, match="№201"):
        s.elba_get_bill("101")
    assert journal(tmp)["bills"]["B1"]["number"] == "201"
    assert s.elba_get_bill("201")["id"] == "B1"


def test_news_sorted_by_id(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)
    f.news = [
        {"id": 1, "newsType": "billPaymentNews", "newsContent": {"billId": "B1", "billStatus": "partiallyPaid",
                                                                   "billSum": 40000, "relatedPaymentsSum": 700}},
        {"id": 0, "newsType": "billPaymentNews", "newsContent": {"billId": "B1", "billStatus": "partiallyPaid",
                                                                   "billSum": 40000, "relatedPaymentsSum": 300}},
    ]
    assert [n["id"] for n in s._news("ORG", 0)] == [0, 1]
    assert s._latest_payments("ORG")["B1"]["relatedPaymentsSum"] == 700


def test_untrack_force_then_track_restores_act(env):
    s, _, tmp = env
    s.elba_create_bill("C1", ITEM, project="site.ru")
    act = s.elba_act_from_bill("B1")
    s.elba_untrack_bill("B1", force=True)
    assert "B1" not in journal(tmp)["bills"]
    s.elba_track_bill("B1")
    e = journal(tmp)["bills"]["B1"]
    assert e["act"] == act["id"] and e["project"] == "site.ru" and "B1" not in journal(tmp).get("untracked", {})
    with pytest.raises(s.ElbaError, match="уже создан"):
        s.elba_act_from_bill("B1")


def test_get_bill_does_not_resurrect_untracked(env):
    s, _, tmp = env
    s.elba_create_bill("C1", ITEM)
    bill = s._fetch_bill("B1")
    s.elba_untrack_bill("B1", force=True)  # между чтением и записью
    assert s._track(bill, only_existing=True) is None
    assert "B1" not in journal(tmp)["bills"]


def test_old_journal_with_cursor_subscribes(env):
    s, f, tmp = env
    (tmp / "journal-ORG.json").write_text(json.dumps({"bills": {}, "news_offset": 0}), encoding="utf-8")
    assert s.elba_payment_news() == {"payments": []} and f.subscriptions == 1
    assert journal(tmp)["newsSubscribed"] is True
    s.elba_payment_news()
    assert f.subscriptions == 1


def test_old_payments_cache_rebuilt_once(env):
    s, f, tmp = env
    s.elba_create_bill("C1", ITEM)
    f.pay("B1", "partiallyPaid", 300)
    f.pay("B1", "partiallyPaid", 700)
    # кэш до 0.1.5: устаревшая сумма и курсор в конце ленты
    j = journal(tmp)
    j.update(payments={"B1": {**f.news[0]["newsContent"]}}, payments_offset=2)
    (tmp / "journal-ORG.json").write_text(json.dumps(j), encoding="utf-8")
    assert s._latest_payments("ORG")["B1"]["relatedPaymentsSum"] == 700
    j = journal(tmp)
    assert j["paymentsSorted"] is True and j["payments_offset"] == 2
    f.news.clear()  # дальше — только из кэша
    assert s._latest_payments("ORG")["B1"]["relatedPaymentsSum"] == 700


def test_link_publish_explicit_qr_updates_journal(env):
    s, _, tmp = env
    s.elba_create_bill("C1", ITEM)
    link = s.elba_document_link("B1")
    s.elba_link_publish(link_id=link["id"], qr_payment=False)
    assert journal(tmp)["bills"]["B1"]["linkPublished"] is False


def test_track_restores_link_publication_as_unknown(env):
    s, _, tmp = env
    s.elba_create_bill("C1", ITEM)
    s.elba_document_link("B1")
    s.elba_untrack_bill("B1", force=True)
    s.elba_track_bill("B1")
    e = journal(tmp)["bills"]["B1"]
    assert e["linkId"] and e["linkPublished"] is None


def test_get_bill_by_link_id(env, monkeypatch):
    s, _, _ = env
    s.elba_create_bill("C1", ITEM)
    link = s.elba_document_link("B1")
    s.elba_act_from_bill("B1")
    upd_link = s.elba_document_link(s.elba_upd_from_bill("B1")["id"])  # D2: у фейка id ссылки — по последней цифре
    # id и адрес ссылки на счёт ведут к самому счёту
    assert s.elba_get_bill(link["id"])["id"] == "B1"
    assert s.elba_get_bill(link["url"])["id"] == "B1"
    # ссылка на УПД — ошибка с id счёта, а не 404
    with pytest.raises(s.ElbaError, match="УПД по счёту B1"):
        s.elba_get_bill(upd_link["id"])
    # чужой адрес с тем же хвостом — не ссылка из журнала: ищется как id счёта
    s._request = lambda *a, **k: (_ for _ in ()).throw(s.ElbaError("404"))
    with pytest.raises(s.ElbaError, match="404"):
        s.elba_get_bill("https://evil.example/x/" + link["id"])
    s._request = env[1]
    # старая запись журнала: только адрес, id ссылки — из адреса, в любом написании
    j = journal(env[2])
    hexid = "a1b2c3d4" + "0" * 24
    j["bills"]["B1"].pop("linkId")
    j["bills"]["B1"]["link"] = "https://elba.example/Documents/" + hexid
    (env[2] / "journal-ORG.json").write_text(json.dumps(j), encoding="utf-8")
    assert s.elba_get_bill(hexid)["id"] == "B1"
    assert s.elba_get_bill("a1b2c3d4-0000-0000-0000-000000000000".upper())["id"] == "B1"
    # сбой журнала не мешает искать по id как есть
    monkeypatch.setattr(s, "_journal", lambda **k: (_ for _ in ()).throw(OSError("disk")))
    assert s.elba_get_bill("B1")["id"] == "B1"


def test_find_contractor_and_async_task(env, monkeypatch):
    s, f, _ = env
    with pytest.raises(s.ElbaError, match="inn или name"):
        s.elba_find_contractor()
    s.elba_create_contractor("ООО Альфа", inn="7700000010")
    assert len(s.elba_find_contractor(name="альфа")) == 1

    # 202 + опрос long-running-tasks: completed и failed
    monkeypatch.setattr(s.time, "sleep", lambda _: None)
    polls = iter([
        (200, {"status": "running"}),
        (200, {"status": "completed", "result": {"contractors": [{"id": "K9", "name": "ООО Бета"}]}}),
    ])

    def async_req(method, path, body=None, query=None):
        if path.endswith("/contractors/search"):
            return 202, {"id": "T1"}
        if path == "/long-running-tasks/T1":
            return next(polls)
        return f(method, path, body, query)

    s._request = async_req
    assert s.elba_find_contractor(inn="7700000020") == [{"id": "K9", "name": "ООО Бета"}]

    s._request = lambda m, p, b=None, q=None: (
        (202, {"id": "T2"}) if p.endswith("/contractors/search")
        else (200, {"status": "failed", "errorDescription": "boom"})
    )
    with pytest.raises(s.ElbaError, match="boom"):
        s.elba_find_contractor(inn="7700000020")


def test_organizations_and_templates(env):
    s, f, _ = env

    def req(method, path, body=None, query=None):
        if path == "/organizations":
            return 200, {"organizations": [{"id": "ORG1", "name": "ИП Тест"}]}
        if path == "/organizations/ORG1/bank-accounts":
            return 200, {"bankAccounts": [{"id": "A1", "closed": False}]}
        if path == "/organizations/ORG/document-templates":
            return 200, {"documentTemplates": [{"id": "T1", "name": "Базовый"}]}
        return f(method, path, body, query)

    s._request = req
    orgs = s.elba_organizations()
    assert orgs["organizations"][0]["bankAccounts"] == [{"id": "A1", "closed": False}]
    assert s.elba_templates() == [{"id": "T1", "name": "Базовый"}]


def test_cli(env, capsys, monkeypatch, tmp_path):
    s, _, _ = env
    s.elba_create_contractor("ООО Гамма", inn="7700000030")

    s._cli(["--help"])
    assert "elba-mcp list" in capsys.readouterr().out

    s._cli(["list"])
    listed = capsys.readouterr().out
    assert "elba_create_bill" in listed and "elba_invoice" not in listed

    # инлайн JSON-строка
    s._cli(["call", "elba_find_contractor", '{"inn": "7700000030"}'])
    assert json.loads(capsys.readouterr().out)[0]["name"] == "ООО Гамма"

    # файл args.json
    argf = tmp_path / "args.json"
    argf.write_text('{"inn": "7700000030"}', encoding="utf-8")
    s._cli(["call", "elba_find_contractor", str(argf)])
    assert json.loads(capsys.readouterr().out)[0]["name"] == "ООО Гамма"

    # stdin "-"
    monkeypatch.setattr(s.sys, "stdin", io.StringIO('{"inn": "7700000030"}'))
    s._cli(["call", "elba_find_contractor", "-"])
    assert json.loads(capsys.readouterr().out)[0]["name"] == "ООО Гамма"

    # @mcp.prompt нельзя вызвать как инструмент
    with pytest.raises(SystemExit, match="нет инструмента elba_invoice"):
        s._cli(["call", "elba_invoice", "{}"])
    # неверные аргументы и ошибка Эльбы — понятный SystemExit
    with pytest.raises(SystemExit, match="неверные аргументы"):
        s._cli(["call", "elba_unpaid", '{"unknown": 1}'])
    with pytest.raises(SystemExit, match="ошибка Эльбы"):
        s._cli(["call", "elba_find_contractor", "{}"])


def test_script_and_pyproject_metadata_in_sync():
    import tomllib
    root = SERVER.parent
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    text = SERVER.read_text(encoding="utf-8")
    m = re.search(r"# /// script\n((?:# .*\n)+)# ///", text)
    assert m, "нет блока PEP 723 # /// script"
    script_toml = "\n".join(line.removeprefix("# ") for line in m.group(1).splitlines())
    script = tomllib.loads(script_toml)
    assert script["requires-python"] == pyproject["requires-python"]
    assert script["dependencies"] == pyproject["dependencies"]


def test_bill_placeholders_defaults_override_and_errors(env, monkeypatch):
    s, f, _ = env
    tag = "Срок действия счета в днях"
    f.templates["T_DAYS"] = {
        "id": "T_DAYS", "name": "Оферта", "documentType": "bill", "withFacture": True,
        "placeholders": [{"name": tag}],
    }
    # без значения тега — ошибка, счёт не создаётся
    with pytest.raises(s.ElbaError, match="не заполнены теги"):
        s.elba_create_bill("C1", ITEM, template_id="T_DAYS")
    # лишний тег, которого нет в шаблоне — ошибка
    with pytest.raises(s.ElbaError, match="нет в шаблоне"):
        s.elba_create_bill("C1", ITEM, template_id="T_DAYS", placeholders={tag: 30, "Чужой": "1"})
    # тег для шаблона без тегов — ошибка
    with pytest.raises(s.ElbaError, match="нет в шаблоне"):
        s.elba_create_bill("C1", ITEM, template_id="T_EMPTY", placeholders={tag: 30})
    # placeholders без template_id — ошибка
    with pytest.raises(s.ElbaError, match="template_id"):
        s.elba_create_bill("C1", ITEM, placeholders={tag: 30})
    # пустое / невалидное значение тега — ошибка
    for bad in ("", "   ", None, True, float("nan")):
        with pytest.raises(s.ElbaError, match="значение"):
            s.elba_create_bill("C1", ITEM, template_id="T_DAYS", placeholders={tag: bad})
    assert f.bills == {}

    # дефолт из ELBA_PLACEHOLDERS (плюс лишний дефолт для другого шаблона не мешает)
    monkeypatch.setenv("ELBA_PLACEHOLDERS", json.dumps({tag: 30, "Другой тег": "x"}, ensure_ascii=False))
    r1 = s.elba_create_bill("C1", ITEM, template_id="T_DAYS")
    assert r1["placeholderItems"] == [{"name": tag, "formatName": tag, "value": "30"}]
    assert r1["placeholders"] == {tag: "30"}
    assert s.elba_get_bill(r1["id"])["placeholders"] == {tag: "30"}

    # шаблон без тегов и счёт без шаблона с заданным ELBA_PLACEHOLDERS создаются спокойно
    s.elba_create_bill("C2", ITEM, template_id="T_EMPTY")
    s.elba_create_bill("C3", ITEM)

    # явное переопределение на время акции (числом)
    r_promo = s.elba_create_bill("C4", ITEM, template_id="T_DAYS", placeholders={tag: 7})
    assert r_promo["placeholders"] == {tag: "7"}

    # битый ELBA_PLACEHOLDERS — понятная ошибка
    for bad_env in ("{not json", '["list"]', '{"": "1"}', json.dumps({tag: ""})):
        monkeypatch.setenv("ELBA_PLACEHOLDERS", bad_env)
        with pytest.raises(s.ElbaError):
            s.elba_create_bill("C5", ITEM, template_id="T_DAYS")


def test_act_placeholders(env, monkeypatch):
    s, f, _ = env
    tag = "Договор №"
    f.templates["T_ACT"] = {
        "id": "T_ACT", "name": "Акт", "documentType": "act", "withFacture": True,
        "placeholders": [{"name": tag}],
    }
    s.elba_create_bill("C1", ITEM)

    with pytest.raises(s.ElbaError, match="не заполнены теги"):
        s.elba_create_act("C1", ITEM, template_id="T_ACT")
    with pytest.raises(s.ElbaError, match="не заполнены теги"):
        s.elba_act_from_bill("B1", template_id="T_ACT")
    with pytest.raises(s.ElbaError, match="нет в шаблоне"):
        s.elba_create_act("C1", ITEM, template_id="T_ACT", placeholders={"НетТакого": "1"})
    assert f.posts == []

    monkeypatch.setenv("ELBA_PLACEHOLDERS", json.dumps({tag: "12/2026"}, ensure_ascii=False))
    s.elba_create_act("C1", ITEM, template_id="T_ACT")
    assert f.posts[-1][1]["placeholderItems"] == [{"name": tag, "value": "12/2026"}]

    s.elba_act_from_bill("B1", template_id="T_ACT", placeholders={tag: "99/2026"})
    assert f.posts[-1][1]["placeholderItems"] == [{"name": tag, "value": "99/2026"}]


def test_repeat_bill_copies_and_overrides_placeholders(env, monkeypatch):
    s, f, _ = env
    tag = "Срок действия счета в днях"
    f.templates["T_DAYS"] = {
        "id": "T_DAYS", "name": "Оферта", "documentType": "bill", "withFacture": True,
        "placeholders": [{"name": tag}],
    }
    monkeypatch.setenv("ELBA_PLACEHOLDERS", json.dumps({tag: "30"}, ensure_ascii=False))
    src = s.elba_create_bill("C1", ITEM, template_id="T_DAYS", placeholders={tag: "14"}, bill_date="2026-10-01")

    # повтор копирует "14" из исходного счёта, а не сбрасывает на дефолт "30"
    rep1 = s.elba_repeat_bill(src["id"], bill_date="2026-11-01")
    assert rep1["placeholders"] == {tag: "14"}

    # как в Swagger PlaceholderItemToRead: name без пробелов, formatName — имя тега из шаблона
    f.bills[src["id"]]["placeholderItems"] = [
        {"name": "СрокДействияСчетаВДнях", "formatName": tag, "value": "14"},
    ]
    assert s.elba_get_bill(src["id"])["placeholders"] == {tag: "14"}
    rep2 = s.elba_repeat_bill(src["id"], bill_date="2026-12-01")
    assert rep2["placeholders"] == {tag: "14"}

    # явное переопределение тега в elba_repeat_bill
    rep3 = s.elba_repeat_bill(src["id"], bill_date="2027-01-01", placeholders={tag: 5})
    assert rep3["placeholders"] == {tag: "5"}
    # лишний тег и пустое переопределение отклоняются даже при валидном унаследованном теге
    with pytest.raises(s.ElbaError, match="нет в шаблоне"):
        s.elba_repeat_bill(src["id"], bill_date="2027-01-15", placeholders={"НетТакого": "1"})
    with pytest.raises(s.ElbaError, match="значение"):
        s.elba_repeat_bill(src["id"], bill_date="2027-01-15", placeholders={tag: ""})

    # если в исходном счёте тег пустой — подставляется дефолт из ELBA_PLACEHOLDERS, без дефолта — ошибка
    f.bills[src["id"]]["placeholderItems"] = [{"name": tag, "formatName": tag, "value": ""}]
    rep4 = s.elba_repeat_bill(src["id"], bill_date="2027-02-01")
    assert rep4["placeholders"] == {tag: "30"}
    monkeypatch.delenv("ELBA_PLACEHOLDERS", raising=False)
    with pytest.raises(s.ElbaError, match="не заполнены теги"):
        s.elba_repeat_bill(src["id"], bill_date="2027-03-01")


def test_env_parses_json_placeholders_from_dotenv(env):
    s, _, tmp = env
    (tmp / ".env").write_text(
        '# комментарий\nELBA_PLACEHOLDERS={"Срок действия счета в днях": "30"}\n',
        encoding="utf-8",
    )
    assert s._default_placeholders() == {"Срок действия счета в днях": "30"}

    (tmp / ".env").write_text(
        "ELBA_PLACEHOLDERS='{\"Срок действия счета в днях\": 30}'\n",
        encoding="utf-8",
    )
    assert s._default_placeholders() == {"Срок действия счета в днях": "30"}


def test_unknown_template_is_error(env):
    s, _, _ = env
    with pytest.raises(s.ElbaError, match="нет в списке шаблонов"):
        s.elba_create_bill("C1", ITEM, template_id="NOPE")


def test_elba_error_text_reaches_mcp_client(env):
    """Текст ElbaError доходит до клиента MCP, а не только «Error executing tool»."""
    import anyio
    s, _, _ = env

    async def call():
        try:
            await s.mcp.call_tool("elba_create_bill", {"contractor_id": "C1", "items": ITEM, "template_id": "NOPE"})
        except Exception as e:
            return str(e)

    msg = anyio.run(call)
    assert "нет в списке шаблонов" in msg


def test_templates_paged_and_show_defaults(env, monkeypatch):
    s, f, _ = env
    tag = "Срок действия счета в днях"
    for i in range(150):
        f.templates[f"X{i}"] = {"id": f"X{i}", "name": "x", "placeholders": []}
    f.templates["LATE"] = {"id": "LATE", "name": "Оферта", "placeholders": [{"name": tag}]}
    monkeypatch.setenv("ELBA_PLACEHOLDERS", json.dumps({tag: 30}))
    listed = s.elba_templates()
    assert len(listed) == 153
    assert listed[-1]["placeholders"] == [{"name": tag, "default": "30"}]
    # шаблон за первой сотней находится
    assert s.elba_create_bill("C1", ITEM, template_id="LATE")["placeholders"] == {tag: "30"}


def test_bool_placeholder_rejected_through_mcp(env):
    import anyio
    s, f, _ = env
    tag = "Срок действия счета в днях"
    f.templates["T_DAYS"] = {"id": "T_DAYS", "name": "Оферта", "placeholders": [{"name": tag}]}

    async def call():
        try:
            await s.mcp.call_tool("elba_create_bill", {"contractor_id": "C1", "items": ITEM,
                                                       "template_id": "T_DAYS", "placeholders": {tag: True}})
        except Exception as e:
            return str(e)

    assert anyio.run(call)  # отказ
    assert not f.bills


def test_malformed_placeholder_readback_keeps_bill(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM, template_id="T1")
    f.bills["B1"]["placeholderItems"] = [None, {"name": "Тег", "value": "1"}]
    got = s.elba_get_bill("B1")
    assert got["placeholders"] == {"Тег": "1"} and "placeholdersWarning" in got
    f.bills["B1"]["placeholderItems"] = [{"name": "Тег", "value": "1"}, {"name": "Тег", "value": "2"}]
    warn = s.elba_get_bill("B1")["placeholdersWarning"]
    assert "одно имя" in warn and "без имени" not in warn
    f.bills["B1"]["placeholderItems"] = [{"name": "Тег", "value": "1"}]
    assert "placeholdersWarning" not in s.elba_get_bill("B1")


def test_template_lookup_lazy_and_bad_list(env, monkeypatch):
    s, f, _ = env
    for i in range(100):
        f.templates[f"X{i}"] = {"id": f"X{i}", "name": "x", "placeholders": []}
    real = s._request
    calls = []

    def req(method, path, body=None, query=None):
        if path.endswith("/document-templates"):
            calls.append(query["offset"])
            if query["offset"]:
                raise s.ElbaError("сбой второй страницы")
        return real(method, path, body, query)

    s._request = req
    s.elba_create_bill("C1", ITEM, template_id="X5")  # шаблон на первой странице — вторая не нужна
    assert calls == [0]
    # кривой ELBA_PLACEHOLDERS не мешает списку шаблонов без тегов
    monkeypatch.setenv("ELBA_PLACEHOLDERS", "{не json")
    s._request = real
    assert len(s.elba_templates()) == 102
    # ответ без documentTemplates — ошибка, а не пустой список
    s._request = lambda *a, **k: (200, {})
    with pytest.raises(s.ElbaError, match="неожиданный ответ"):
        s.elba_templates()


def test_unexpected_exception_text_reaches_mcp_client(env):
    """Неожиданный ответ Эльбы (нет поля) — текстом клиенту, а не голое «Error executing tool»."""
    import anyio
    s, _, _ = env
    s._request = lambda *a, **k: (200, {"что-то": []})

    async def call(name, args):
        try:
            await s.mcp.call_tool(name, args)
        except Exception as e:
            return str(e)

    msg = anyio.run(call, "elba_find_contractor", {"inn": "7700000030"})
    assert "KeyError" in msg and "contractors" in msg and "документ мог создаться" not in msg
    msg = anyio.run(call, "elba_create_contractor", {"name": "ООО Тест", "inn": "7700000031"})
    assert "документ мог создаться" in msg
    s._request = lambda *a, **k: (200, None)  # пустой ответ — TypeError в инструменте-обновлении
    msg = anyio.run(call, "elba_track_bill", {"bill_id": "B1"})
    assert "повторите вызов" in msg and "документ мог создаться" not in msg

    def put_fails(method, *a, **k):
        raise RuntimeError("сбой PUT")

    s._request = put_fails
    msg = anyio.run(call, "elba_link_publish", {"link_id": "L1", "published": False, "qr_payment": False})
    assert "публикация ссылки могла измениться" in msg and "документ мог создаться" not in msg


def test_sums_with_nds(env):
    s, f, _ = env
    with pytest.raises(s.ElbaError, match="sums_with_nds"):
        s.elba_create_bill("C1", ITEM, sums_with_nds=True)
    assert not f.bills
    r = s.elba_create_bill("C1", ITEM, with_nds=True, nds_rate="nds20", sums_with_nds=True)
    assert f.bills[r["id"]]["sumsWithNds"] is True
    # повтор наследует «в том числе» и при явных items
    rep = s.elba_repeat_bill(r["id"], bill_date="2027-01-01", items=[{"name": "Январь", "price": 120000}])
    assert f.bills[rep["id"]]["sumsWithNds"] is True
    # null у образца не превращается в false
    f.bills[r["id"]]["sumsWithNds"] = None
    s.elba_repeat_bill(r["id"], bill_date="2027-02-01", allow_duplicate=True)
    assert f.bills["B3"]["sumsWithNds"] is None  # Fake хранит отправленное: поле не передано
    s.elba_create_act("C1", ITEM, with_nds=True, nds_rate="nds20", sums_with_nds=True)
    assert f.posts[-1][1]["sumsWithNDS"] is True
    s.elba_create_upd("C1", ITEM, with_nds=True, nds_rate="nds20")
    assert f.posts[-1][1]["sumsWithNDS"] is False  # явное «НДС сверху»
    with pytest.raises(s.ElbaError, match="sums_with_nds"):
        s.elba_create_upd("C1", ITEM, sums_with_nds=True)


def test_api_key_never_in_error(tmp_path, monkeypatch):
    s = load()  # настоящий _request, без Fake; сеть не нужна — ключ отклоняется до запроса
    s.HERE = tmp_path
    for bad in ("SECRETVALUE\nkey", "SECRET VALUE", "SECRETVALUEключ"):
        monkeypatch.setenv("ELBA_API_KEY", bad)
        with pytest.raises(s.ElbaError) as e:
            s._request("GET", "/organizations")
        assert "SECRET" not in str(e.value)
    # хвостовой перевод строки от копирования просто срезается
    monkeypatch.setenv("ELBA_API_KEY", "SECRETVALUE\n")
    monkeypatch.setattr(s.urllib.request, "urlopen", lambda req, timeout: (_ for _ in ()).throw(OSError("нет сети")))
    with pytest.raises(s.ElbaError, match="нет сети") as e:
        s._request("GET", "/organizations")
    assert "SECRET" not in str(e.value)


def test_bill_readback_failure_keeps_id(env):
    s, _, _ = env
    real = s._request

    def empty_get(method, path, body=None, query=None):
        if method == "GET" and "/bills/" in path:
            return 200, None  # пустое тело — TypeError в чтении
        return real(method, path, body, query)

    s._request = empty_get
    out = s.elba_create_bill("C1", ITEM)
    assert out["id"] == "B1" and "не создавайте заново" in out["warning"]
    assert s._tracked("B1") is not None


def test_bool_price_rejected_through_mcp(env):
    import anyio
    s, f, _ = env

    async def call():
        try:
            await s.mcp.call_tool("elba_create_bill", {"contractor_id": "C1",
                                                       "items": [{"name": "Услуга", "price": True}]})
        except Exception as e:
            return str(e)

    assert anyio.run(call)
    assert not f.bills


def test_from_bill_guards(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)
    f.bills["B1"]["status"] = "rejected"
    with pytest.raises(s.ElbaError, match="отменён"):
        s.elba_act_from_bill("B1")
    with pytest.raises(s.ElbaError, match="отменён"):
        s.elba_upd_from_bill("B1")
    f.bills["B1"]["status"] = "notPaid"
    f.bills["B1"]["warehouseItems"][0]["unitName"] = None
    with pytest.raises(s.ElbaError, match="unitName"):
        s.elba_act_from_bill("B1")
    f.bills["B1"]["warehouseItems"][0]["unitName"] = "усл."
    f.bills["B1"]["contractorId"] = None
    with pytest.raises(s.ElbaError, match="нет контрагента"):
        s.elba_act_from_bill("B1")
    with pytest.raises(s.ElbaError, match="нет контрагента"):
        s.elba_repeat_bill("B1", bill_date="2027-01-01")
    assert not f.posts


def test_template_type_and_blank_id(env):
    s, f, _ = env
    f.templates["T_ACT"] = {"id": "T_ACT", "name": "Акт", "documentType": "act", "placeholders": []}
    with pytest.raises(s.ElbaError, match="для документов act"):
        s.elba_create_bill("C1", ITEM, template_id="T_ACT")
    r = s.elba_create_bill("C1", ITEM, template_id="  ")
    assert f.bills[r["id"]]["templateId"] is None


def test_find_contractor_strips(env):
    s, _, _ = env
    s.elba_create_contractor("ООО Гамма", inn="7700000030")
    assert s.elba_find_contractor(inn=" 7700000030 ")[0]["name"] == "ООО Гамма"
    with pytest.raises(s.ElbaError, match="укажите inn"):
        s.elba_find_contractor(inn="  ")


def test_cli_type_error_inside_tool_is_not_bad_args(env, monkeypatch):
    s, _, _ = env
    s._request = lambda *a, **k: (200, {"warehouseItems": 5})
    with pytest.raises(TypeError):  # TypeError внутри инструмента — не SystemExit «неверные аргументы»
        s._cli(["call", "elba_get_bill", '{"bill_id": "B1"}'])
    with pytest.raises(SystemExit, match="неверные аргументы"):
        s._cli(["call", "elba_get_bill", '{"bill": "B1"}'])


def test_duplicate_compares_amount_payable(env):
    s, f, _ = env
    s.elba_create_bill("C1", [{"name": "x", "price": 100}], with_nds=True, nds_rate="nds20")
    # 120 «в том числе НДС» = 100 + 20% сверху — тот же счёт к оплате
    with pytest.raises(s.ElbaError, match="allow_duplicate"):
        s.elba_create_bill("C1", [{"name": "x", "price": 120}], with_nds=True, nds_rate="nds20", sums_with_nds=True)
    # 100 «в том числе» — другая сумма, не дубль
    s.elba_create_bill("C1", [{"name": "x", "price": 100}], with_nds=True, nds_rate="nds20", sums_with_nds=True)
    assert len(f.bills) == 2


def test_from_bill_keeps_bank_account_of_bill(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)
    f.bills["B1"]["bankAccountId"] = None
    s.elba_act_from_bill("B1")
    assert "bankAccountId" not in f.posts[-1][1]


def test_duplicate_legacy_entry_and_rounding(env, tmp_path):
    s, _, _ = env
    s.elba_create_bill("C1", [{"name": "x", "price": 100}], with_nds=True, nds_rate="nds20")
    # запись до 0.1.3: requested без НДС сверху и без пометки
    path = tmp_path / "journal-ORG.json"
    j = json.loads(path.read_text(encoding="utf-8"))
    j["bills"]["B1"].update(requested=100)
    j["bills"]["B1"].pop("requestedPayable")
    path.write_text(json.dumps(j), encoding="utf-8")
    with pytest.raises(s.ElbaError, match="allow_duplicate"):
        s.elba_create_bill("C1", [{"name": "x", "price": 100}], with_nds=True, nds_rate="nds20")
    # одинаковые суммы к оплате на границе полкопейки дают один ключ
    a = s._payable([{"price": 8.75, "quantity": 1, "ndsRate": "nds22"}], True, False)
    b = s._payable([{"price": 21.35, "quantity": 0.5, "ndsRate": "nds22"}], True, True)
    assert a == b == 10.68
    # запись до 0.1.3 со старым округлением float: 5.35 × 0.5 хранилось как 2.67
    s.elba_create_bill("C2", [{"name": "y", "price": 5.35, "quantity": 0.5}])
    j = json.loads(path.read_text(encoding="utf-8"))
    bid = next(b for b, e in j["bills"].items() if e["contractorId"] == "C2")
    j["bills"][bid].update(requested=2.67)
    j["bills"][bid].pop("requestedPayable")
    path.write_text(json.dumps(j), encoding="utf-8")
    with pytest.raises(s.ElbaError, match="allow_duplicate"):
        s.elba_create_bill("C2", [{"name": "y", "price": 5.35, "quantity": 0.5}])


def test_readback_failure_marks_payable(env):
    s, f, _ = env
    real = s._request

    def get_fails(method, path, body=None, query=None):
        if method == "GET" and "/bills/" in path:
            raise s.ElbaError("HTTP 503")
        return real(method, path, body, query)

    s._request = get_fails
    s.elba_create_bill("C1", [{"name": "x", "price": 100}])
    assert s._tracked("B1")["requestedPayable"] is True
    s.elba_create_bill("C1", [{"name": "x", "price": 100}], with_nds=True, nds_rate="nds20")  # к оплате 120 — не дубль
    assert len(f.bills) == 2


def test_from_bill_without_bank_and_several_accounts(env):
    s, f, _ = env
    s.elba_create_bill("C1", ITEM)
    f.bills["B1"]["bankAccountId"] = None
    real = s._request

    def two(method, path, body=None, query=None):
        if path.endswith("/bank-accounts"):  # второй открытый — на второй странице
            if query["offset"] == 0:
                return 200, {"bankAccounts": [{"id": "A1", "closed": False}]
                             + [{"id": f"Z{i}", "closed": True} for i in range(99)]}
            return 200, {"bankAccounts": [{"id": "A2", "closed": False}]}
        return real(method, path, body, query)

    s._request = two
    with pytest.raises(s.ElbaError, match="не указан банковский счёт"):
        s.elba_act_from_bill("B1")
    assert not f.posts


def test_partial_readback_keeps_requested(env):
    s, _, _ = env
    real = s._request

    def partial(method, path, body=None, query=None):
        code, res = real(method, path, body, query)
        if method == "GET" and "/bills/" in path:
            res["warehouseItems"][0]["price"] = None
        return code, res

    s._request = partial
    s.elba_create_bill("C1", [{"name": "x", "price": 100}], with_nds=True, nds_rate="nds20")
    e = s._tracked("B1")
    assert e["requested"] == 120 and e["requestedPayable"] is True
    with pytest.raises(s.ElbaError, match="allow_duplicate"):
        s.elba_create_bill("C1", [{"name": "x", "price": 100}], with_nds=True, nds_rate="nds20")
    # перечитали позже, цены всё ещё нет — сумма и пометка уходят вместе
    s.elba_track_bill("B1")
    assert "requested" not in s._tracked("B1") and "requestedPayable" not in s._tracked("B1")
