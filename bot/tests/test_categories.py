"""T-083: 勘定科目の追加。API・パネル・LINE で一覧が一致し、課税仕入れにならない科目は税率 対象外が既定。"""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import reports

ADMIN = {"X-Admin-Key": "test-admin"}
TS = Path(__file__).resolve().parents[2] / "dashboard-next" / "app" / "lib" / "api.ts"
NEW = ["車両費", "燃料費", "修繕費", "リース料", "廃棄物処分費", "荷造運賃", "損害保険料", "租税公課",
       "福利厚生費", "給料賃金", "利子割引料", "貸倒金"]


@pytest.fixture()
def auth(bot):
    c = TestClient(bot.app)
    tok = c.post("/api/v1/admin/tokens", json={"user_id": "CAT1"}, headers=ADMIN).json()["token"]
    c.headers["Authorization"] = f"Bearer {tok}"
    return c


def _ts_list(name: str) -> list[str]:
    m = re.search(rf"export const {name} = \[(.*?)\];", TS.read_text(encoding="utf-8"), re.S)
    assert m, name
    return re.findall(r'"([^"]+)"', m.group(1))


def test_panel_lists_match_api():
    import api
    assert _ts_list("CATEGORIES") == api.CATEGORIES
    assert _ts_list("NON_TAX_CATEGORIES") == list(api.NON_TAX_CATEGORIES)
    assert len(set(api.CATEGORIES)) == len(api.CATEGORIES) and "減価償却費" not in api.CATEGORIES


def test_form_fixed_categories_are_selectable():
    """決算書の固定科目は、固定資産台帳から入る減価償却費を除きすべて選べる。"""
    import api
    assert {n for _, n in reports.FIXED} - {"減価償却費"} <= set(api.CATEGORIES)


@pytest.mark.parametrize("cat", NEW)
def test_new_categories_are_saved_and_reach_pl(auth, cat):
    r = auth.post("/api/v1/entries", json={"date": "2025-04-10", "kind": "exp", "store": "取引先", "amount": 11000,
                                           "category": cat, "rate": 0})
    assert r.status_code == 201, r.text
    pl = auth.get("/api/v1/pl?year=2025").json()
    assert {"category": cat, "amount": 11000} in pl["expenses"]


def test_rate_for_category():
    from api import rate_for_category
    assert rate_for_category("損害保険料", "消耗品費", 10) == 0
    assert rate_for_category("車両費", "損害保険料", 0) == 10
    assert rate_for_category("車両費", "消耗品費", 8) == 8
    assert rate_for_category("車両費", "消耗品費", 0) == 0   # 利用者が選んだ対象外は保つ


def test_line_category_change_sets_rate(bot):
    import store
    bot.respond("CATL", "保険会社 12000")
    msg, options = bot.respond("CATL", "科目変更")
    assert len(options) <= 13 and "科目:修繕費" in msg
    bot.respond("CATL", "科目:損害保険料")
    e = store.last_entry("CATL")
    assert (e["category"], e["rate"]) == ("損害保険料", 0)
    bot.respond("CATL", "科目:車両費")
    e = store.last_entry("CATL")
    assert (e["category"], e["rate"]) == ("車両費", 10)


def test_insurance_gives_no_input_tax(auth):
    for cat, rate in (("損害保険料", 0), ("車両費", 10)):
        auth.post("/api/v1/entries", json={"date": "2025-04-10", "kind": "exp", "store": "x", "amount": 11000,
                                           "category": cat, "rate": rate})
    r = auth.get("/api/v1/tax/consumption?year=2025").json()
    assert r["input_tax"] == 800   # 車両費のみ: 1,000 × 経過措置 80%
