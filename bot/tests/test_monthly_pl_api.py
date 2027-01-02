"""T-084 / T-085: API（認証・帳簿の分離・設定・出力）。"""
import io
import zipfile

import pytest
from fastapi.testclient import TestClient

import receipt_zip

ADMIN = {"X-Admin-Key": "test-admin"}
JPEG = b"\xff\xd8\xff\xe0fake"


@pytest.fixture()
def client(bot, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    return TestClient(bot.app)


def tok(client, uid):
    return {"Authorization": "Bearer " + client.post("/api/v1/admin/tokens", json={"user_id": uid}, headers=ADMIN).json()["token"]}


def test_calendar_year_matches_pl(client):
    import store
    h = tok(client, "UM")
    for m in range(1, 13):
        store.add_entry("UM", {"date": f"2025-{m:02d}-15", "kind": "exp", "store": "通信", "amount": 1001, "category": "通信費", "rate": 10})
        store.add_entry("UM", {"date": f"2025-{m:02d}-20", "kind": "inc", "store": "客", "amount": 10_000, "category": "売上高", "rate": 10})
    client.put("/api/v1/settings/apportionment", json={"items": [{"category": "通信費", "pct": 33}]}, headers=h)
    client.post("/api/v1/assets", json={"name": "PC", "acquired": "2025-07-10", "in_service": "2025-07-10", "cost": 500_000, "life": 4}, headers=h)
    pl = client.get("/api/v1/pl?year=2025", headers=h).json()
    m = client.get("/api/v1/pl/monthly?start=2025-01", headers=h).json()
    assert m["totals"]["sales"]["total"] == pl["revenue"]
    assert m["totals"]["outsourcing"]["total"] + m["totals"]["expenses"]["total"] == pl["expenses_total"]
    assert m["totals"]["profit"]["total"] == pl["income_before_blue"]


def test_auth_validation_and_isolation(client):
    import store
    a, b = tok(client, "UA"), tok(client, "UB")
    store.add_entry("UA", {"date": "2025-05-01", "kind": "inc", "store": "客", "amount": 5, "category": "売上高", "rate": 10})
    assert client.get("/api/v1/pl/monthly").status_code == 401
    assert client.get("/api/v1/reports/monthly-pl.xlsx").status_code == 401
    for bad in ("2025", "2025-13", "1999-01", "2036-01"):
        assert client.get(f"/api/v1/pl/monthly?start={bad}", headers=a).status_code == 400
    assert client.get("/api/v1/pl/monthly?start=2025-04", headers=a).json()["totals"]["sales"]["total"] == 5
    assert client.get("/api/v1/pl/monthly?start=2025-04", headers=b).json()["totals"]["sales"]["total"] == 0
    r = client.get("/api/v1/reports/monthly-pl.xlsx?start=2025-04", headers=a)
    assert r.status_code == 200 and r.content[:2] == b"PK" and "monthly-pl-2025-04-2026-03.xlsx" in r.headers["content-disposition"]


def test_fiscal_start_is_saved_per_ledger_and_survives_profile_update(client):
    a, b = tok(client, "UA"), tok(client, "UB")
    assert client.put("/api/v1/settings/fiscal-start", json={"month": 3}, headers=a).json() == {"fiscal_start_month": 3}
    assert client.put("/api/v1/settings/fiscal-start", json={"month": 13}, headers=a).status_code == 422
    client.put("/api/v1/profile", json={"business_name": "新社名", "registration_no": "", "individual": False}, headers=a)
    assert client.get("/api/v1/profile", headers=a).json()["fiscal_start_month"] == 3
    assert client.get("/api/v1/pl/monthly", headers=a).json()["fiscal_start_month"] == 3
    assert client.get("/api/v1/pl/monthly", headers=b).json()["fiscal_start_month"] == 1


def test_receipt_zip_names():
    assert receipt_zip.folder("2027-01-02") == "2027-01/2027-01-02-土"
    assert receipt_zip.file_stem("2027-01-02", 2914, "福利厚生費", "イオンスタイル-名古屋則武店") == \
        "2027-01-02    0,002,914-福利厚生費-イオンスタイル-名古屋則武店"
    assert receipt_zip.safe("../../etc:pass?") == "_.._etc_pass_" and receipt_zip.safe(" ..") == "不明"
    e = {"d": "2027-01-02", "category": "雑費", "store": "店", "amount": 100}
    got = receipt_zip.plan([{**e, "image_path": "a"}, {**e, "image_path": "b"}, {**e, "amount": 900, "category": "会議費", "image_path": "b"},
                            {**e, "image_path": "c"}, {**e, "image_path": ""}])
    assert [g["name"].split("/")[-1] for g in got] == ["2027-01-02    0,000,100-雑費-店", "2027-01-02    0,001,000-会議費-店",
                                                       "2027-01-02    0,000,100-雑費-店-2"]


def test_receipt_zip_endpoint(client, tmp_path):
    import store
    a, b = tok(client, "UA"), tok(client, "UB")
    (tmp_path / "receipts").mkdir()
    (tmp_path / "receipts" / "x.jpg").write_bytes(JPEG)
    e = {"date": "2027-01-02", "kind": "exp", "store": "店", "amount": 2914, "category": "雑費", "rate": 10}
    store.add_entry("UA", e, image_path="receipts/x.jpg")
    store.add_entry("UA", {**e, "date": "2027-01-03"}, image_path="receipts/lost.jpg")
    store.add_entry("UA", {**e, "date": "2027-02-01"}, image_path="receipts/x.jpg")
    assert client.get("/api/v1/reports/receipts.zip?month=2027-01").status_code == 401
    assert client.get("/api/v1/reports/receipts.zip?month=2027-1", headers=a).status_code == 400
    assert client.get("/api/v1/reports/receipts.zip?month=2027-01", headers=b).status_code == 404
    z = zipfile.ZipFile(io.BytesIO(client.get("/api/v1/reports/receipts.zip?month=2027-01", headers=a).content))
    name = "2027-01/2027-01-02-土/2027-01-02    0,002,914-雑費-店.jpg"
    assert sorted(z.namelist()) == sorted([name, "README.txt"]) and z.read(name) == JPEG
    assert "2027-01-03" in z.read("README.txt").decode("utf-8-sig")


def test_receipt_zip_limit(client, monkeypatch):
    import store
    h = tok(client, "UA")
    monkeypatch.setattr(receipt_zip, "MAX_IMAGES", 1)
    for i in range(2):
        store.add_entry("UA", {"date": "2027-01-02", "kind": "exp", "store": "店", "amount": 1, "category": "雑費", "rate": 10}, image_path=f"receipts/{i}.jpg")
    assert client.get("/api/v1/reports/receipts.zip?month=2027-01", headers=h).status_code == 413
