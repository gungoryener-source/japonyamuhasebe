"""T-084: 月次損益計算書。"""
import io
from datetime import date

import openpyxl
import pytest

import monthly_pl as mp
import store
from tax import depreciation as dep

ORDER = ["売上高", "消耗品費", "通信費", "燃料費", "雑費"]


@pytest.fixture()
def db(tmp_path, monkeypatch):
    import os
    monkeypatch.setenv("DB_PATH", str(tmp_path / "m.db"))
    if os.environ.get("DATABASE_URL"):
        with store.tx() as con:
            con.execute("DROP TABLE IF EXISTS entries, profiles, bank_tx, apportionments, fixed_assets, audit_log")
    store.init_db()


def add(d, kind, shop, amount, cat, *, img="", source="WEB", uid="U"):
    return store.add_entry(uid, {"date": d, "kind": kind, "store": shop, "amount": amount, "category": cat, "rate": 10,
                                 "invoice_no": ""}, image_path=img, source=source)


@pytest.mark.parametrize("total,parts", [(0, 3), (1, 3), (100, 3), (62_500, 6), (7, 12)])
def test_spread_keeps_total(total, parts):
    out = mp.spread(total, parts)
    assert len(out) == parts and sum(out) == total and max(out) - min(out) <= 1


@pytest.mark.parametrize("pct", [0, 1, 33, 50, 99, 100])
def test_apportion_total_is_floor_of_annual(pct):
    a = [101, 0, 99, 1, 1, 1, 0, 0, 5, 777, 3, 10]
    out = mp.apportion(a, pct)
    assert sum(out) == sum(a) * pct // 100 and all(0 <= x for x in out)


def test_months_and_default_start():
    assert mp.months_from("2025-03")[0] == "2025-03" and mp.months_from("2025-03")[-1] == "2026-02"
    d = date(2026, 3, 31)
    assert mp.default_start({"individual": 1}, d) == "2026-01"
    assert mp.default_start({"individual": 0}, d) == "2025-04"
    assert mp.default_start({"individual": 0}, date(2026, 4, 1)) == "2026-04"
    assert mp.default_start({"individual": 0, "fiscal_start_month": 3}, d) == "2026-03"


def test_collect_sections_totals_and_period(db):
    add("2025-02-28", "exp", "範囲外", 999, "雑費")
    add("2026-03-01", "exp", "範囲外", 999, "雑費")
    add("2025-03-01", "exp", "他社", 999, "雑費", uid="OTHER")
    add("2025-03-01", "inc", "徳山工業", 1000, "売上高", source="BANK")
    add("2026-02-28", "inc", "アイ商事", 3000, "売上高")
    add("2025-03-05", "exp", "外注先", 400, "外注工賃", img="receipts/a.jpg")
    add("2025-03-31", "exp", "給油所", 100, "燃料費")
    add("2025-04-01", "inc", "JA", 7, "受取利息", source="BANK")
    res, rows = mp.collect("U", "2025-03", [], ORDER)
    assert len(rows) == 5
    assert [x["label"] for x in res["sales"]] == ["アイ商事", "徳山工業"]      # 金額の大きい順
    t = res["totals"]
    assert t["sales"]["total"] == 4000 and t["outsourcing"]["total"] == 400 and t["expenses"]["total"] == 100
    assert t["profit"]["amounts"][:2] == [500, 7] and t["profit"]["amounts"][11] == 3000 and t["profit"]["total"] == 3507
    assert t["operating"]["total"] == 3500                                      # 受取利息は営業利益に入れない
    # 画像・通帳のない経費だけが「証憑なし」
    assert res["checks"]["no_evidence"] == {"count": 1, "amount": 100}
    assert res["expenses"][0]["no_evidence"][0] == 100 and res["outsourcing"][0]["no_evidence"][0] == 0


def test_customers_over_limit_are_merged(db):
    for i in range(mp.TOP_CUSTOMERS + 3):
        add("2025-05-01", "inc", f"客{i:02d}", 100 + i, "売上高")
    res, _ = mp.collect("U", "2025-03", [], ORDER)
    assert len(res["sales"]) == mp.TOP_CUSTOMERS + 1 and res["sales"][-1]["label"] == mp.OTHER_CUSTOMERS
    assert res["sales"][-1]["total"] == 100 + 101 + 102
    assert res["totals"]["sales"]["total"] == sum(100 + i for i in range(mp.TOP_CUSTOMERS + 3))


@pytest.mark.parametrize("raw,name", [
    ("株式会社MRF 請求書0063", "株式会社MRF"), ("ナンショー株式会社　請求書 No.71", "ナンショー株式会社"),
    ("青井商事 INV-2026-0418", "青井商事"), ("青井商事（請求書12）", "青井商事"),
    ("請求書0063", "請求書0063"), ("徳山工業", "徳山工業"), ("セブン-イレブン 123", "セブン-イレブン 123"), ("請求書作成社", "請求書作成社")])
def test_customer_name(raw, name):
    assert mp.customer_name(raw) == name


def test_sales_grouped_by_customer_not_invoice(db):
    add("2025-05-01", "inc", "株式会社MRF 請求書0063", 100, "売上高")
    add("2025-06-01", "inc", "株式会社MRF 請求書0064", 200, "売上高")
    res, _ = mp.collect("U", "2025-03", [], ORDER)
    assert [(x["label"], x["total"]) for x in res["sales"]] == [("株式会社MRF", 300)]


def test_duplicates_and_same_image_is_not_duplicate(db):
    for _ in range(2):
        add("2025-06-01", "exp", "給油所", 5000, "燃料費")
    add("2025-06-02", "exp", "給油所", 5000, "燃料費")
    for _ in range(2):  # 1枚のレシートの内訳
        add("2025-06-03", "exp", "商店", 300, "消耗品費", img="receipts/same.jpg")
    res, _ = mp.collect("U", "2025-03", [], ORDER)
    d = res["checks"]["duplicates"]
    assert d["count"] == 1 and d["rows"][0]["date"] == "2025-06-01" and d["rows"][0]["count"] == 2


def test_bank_open_rows(db):
    store.insert_bank_rows("U", [
        {"d": "2025-06-09", "description": "ホンゴウ", "amount": 2_000_000, "balance": 1},
        {"d": "2025-06-10", "description": "フメイ", "amount": -500, "balance": 2},
        {"d": "2025-06-11", "description": "ATM", "amount": -900, "balance": 3},
        {"d": "2025-06-12", "description": "ホケン", "amount": -700, "balance": 4},
        {"d": "2026-03-01", "description": "範囲外", "amount": 9, "balance": 5}])
    ids = {b["description"]: b["id"] for b in store.list_bank_tx("U")}
    store.update_bank_tx("U", ids["ATM"], status="excluded")
    eid = add("2025-06-12", "exp", "保険", 700, "雑費")          # 手入力の記録でも通帳と結び付いていれば証憑あり
    store.update_bank_tx("U", ids["ホケン"], entry_id=eid, status="confirmed")
    ck = mp.collect("U", "2025-03", [], ORDER)[0]["checks"]
    assert ck["bank_in"] == {"count": 1, "amount": 2_000_000} and ck["bank_out"] == {"count": 1, "amount": 500}
    assert [b["description"] for b in ck["bank_rows"]] == ["ホンゴウ", "フメイ"]
    assert ck["no_evidence"]["count"] == 0


def _asset(**k):
    base = dict(id=1, name="PC", acquired=date(2025, 7, 10), in_service=date(2025, 7, 10), cost=500_000, life=4)
    return dep.Asset(**{**base, **k})


@pytest.mark.parametrize("a", [_asset(), _asset(business_pct=33), _asset(method="small", cost=250_001),
                               _asset(method="lump", cost=150_000)])
def test_depreciation_calendar_year_equals_schedule(a):
    for y in (2025, 2026, 2028, 2029):
        assert sum(mp.depreciation_by_month([a], mp.months_from(f"{y}-01"))) == dep.schedule([a], y).total_expense


def test_depreciation_starts_in_service_month():
    out = mp.depreciation_by_month([_asset()], mp.months_from("2025-03"))
    assert out[:4] == [0, 0, 0, 0] and all(x > 0 for x in out[4:])


def test_xlsx_values_and_formula_injection(db):
    add("2025-03-01", "inc", "=HYPERLINK(\"http://x\")", 1000, "売上高")
    add("2025-03-02", "exp", "+cmd", 300, "消耗品費")
    store.set_apportionments("U", {"消耗品費": 50})
    res, rows = mp.collect("U", "2025-03", [], ORDER)
    assert res["expenses"][0]["total"] == 150 and res["expenses"][0]["business_pct"] == 50
    wb = openpyxl.load_workbook(io.BytesIO(mp.render_xlsx(res, rows, {"business_name": "テスト合同会社"})))
    assert wb.sheetnames == ["月次損益計算書", "確認が必要な点", "仕訳明細"]
    ws = wb["月次損益計算書"]
    by = {str(r[0].value).strip("　 "): r for r in ws.iter_rows(min_row=5) if r[0].value}
    assert by["利益"][1].value == 850 and by["利益"][13].value == 850 and by["売上高 合計"][13].value == 1000
    assert by["消耗品費（事業割合 50%）"][1].fill.fgColor.rgb.endswith("FFF2CC")
    assert all(c.data_type != "f" for w in wb for row in w.iter_rows() for c in row)
