"""月次損益計算書（T-084）— 勘定科目 × 12か月の損益と、確認が必要な点。

会計年度の開始月は帳簿ごとに設定できる（profiles.fiscal_start_month、0 = 未設定 → 個人は1月、法人は4月）。
金額は税込経理。家事按分・減価償却費は `/pl` と同じ規則で、暦年（1月開始）の合計は `/pl` と一致する:
- 家事按分: 年間合計に一度だけ floor。月別は累計の差で割り振るため、月の合計 = 年間の額。
- 減価償却費: 暦年ごとの必要経費算入額を、その年の償却月に均等に割り振る（端数は後の月）。
計算結果の表示であり、税務相談ではない。
"""
from __future__ import annotations

import io
import re
from datetime import date

import store
from tax import depreciation as dep

OUTSOURCING = "外注工賃"
SALES = "売上高"
TOP_CUSTOMERS = 10
OTHER_CUSTOMERS = "その他の売上先"
MAX_LIST = 100
_INVOICE_SUFFIX = re.compile(r"[\s　]*[（(]?(?:請求書|INV)[\s　]*[-‐No.№:：]*[\s　]*\d[\d-]*[）)]?$")
NOTE = "税込経理（消費税込みの金額）で集計しています。申告前に税理士・税務署に確認してください。"


def default_start_month(profile: dict) -> int:
    m = int(profile.get("fiscal_start_month") or 0)
    return m if 1 <= m <= 12 else (1 if profile.get("individual", 1) else 4)


def default_start(profile: dict, today: date) -> str:
    """今日を含む会計年度の開始月（YYYY-MM）。"""
    m = default_start_month(profile)
    return f"{today.year if today.month >= m else today.year - 1}-{m:02d}"


def customer_name(shop: str) -> str:
    """「株式会社MRF 請求書0063」→「株式会社MRF」。請求書番号ごとに売上先が分かれないようにする。"""
    return _INVOICE_SUFFIX.sub("", shop) or shop


def months_from(start: str) -> list[str]:
    y, m = map(int, start.split("-"))
    i = y * 12 + m - 1
    return [f"{k // 12:04d}-{k % 12 + 1:02d}" for k in range(i, i + 12)]


def spread(total: int, parts: int) -> list[int]:
    """total を parts 個に割る（累計の差。合計は必ず total）。"""
    return [total * (k + 1) // parts - total * k // parts for k in range(parts)]


def apportion(amounts: list[int], pct: int) -> list[int]:
    """月別金額 × 事業割合。合計 = floor(年間合計 × pct / 100)（/pl と同じ）。"""
    out, cum, prev = [], 0, 0
    for a in amounts:
        cum += a
        cur = cum * pct // 100
        out.append(cur - prev)
        prev = cur
    return out


def depreciation_by_month(assets: list["dep.Asset"], months: list[str]) -> list[int]:
    idx = {m: i for i, m in enumerate(months)}
    out = [0] * 12
    for year in sorted({int(m[:4]) for m in months}):
        for a in assets:
            row = dep.year_row(a, year)
            if row is None or not row.expense:
                continue
            first = a.in_service.month if a.in_service.year == year else 1
            used = [first] if a.method == "small" else list(range(first, 13))
            for mo, v in zip(used, spread(row.expense, len(used))):
                i = idx.get(f"{year:04d}-{mo:02d}")
                if i is not None:
                    out[i] += v
    return out


def has_evidence(e: dict, bank_entry_ids: set[int]) -> bool:
    """領収書画像・通帳明細・発行した請求書・仕切書のいずれかに結び付いた記録か。"""
    src = str(e.get("source") or "")
    return bool(e.get("image_path")) or src in ("BANK", "INVOICE") or src.startswith("仕切書") or e["id"] in bank_entry_ids


def _bank_rows(user_id: str, d0: str, d1: str) -> list[dict]:
    with store.tx() as con:
        return [dict(r) for r in con.execute(
            "SELECT id, d, description, amount, entry_id, invoice_no, status FROM bank_tx WHERE user_id=? ORDER BY d, id",
            (user_id,)).fetchall() if r["entry_id"] or d0 <= r["d"] <= d1]


def collect(user_id: str, start: str, assets: list["dep.Asset"], order: list[str]) -> tuple[dict, list[dict]]:
    """(API の応答, 期間内の仕訳)。order = 経費科目の表示順。"""
    months = months_from(start)
    d0, d1 = f"{months[0]}-01", f"{months[-1]}-31"
    idx = {m: i for i, m in enumerate(months)}
    rows = store.entries_in_range(user_id, d0, d1)
    bank = _bank_rows(user_id, d0, d1)
    linked = {int(b["entry_id"]) for b in bank if b["entry_id"]}

    groups: dict[tuple[str, str], dict] = {}
    dup: dict[tuple, list[dict]] = {}
    missing_n = missing_amt = 0
    for e in rows:
        if e["kind"] == "inc":
            key = ("sales", customer_name(e["store"])) if e["category"] == SALES else ("other_income", e["category"])
        else:
            key = ("outsourcing" if e["category"] == OUTSOURCING else "expenses", e["category"])
        g = groups.setdefault(key, {"amounts": [0] * 12, "no_evidence": [0] * 12})
        i = idx[e["d"][:7]]
        g["amounts"][i] += e["amount"]
        e["evidence"] = has_evidence(e, linked)
        if not e["evidence"]:
            g["no_evidence"][i] += e["amount"]
            if e["kind"] == "exp":
                missing_n += 1
                missing_amt += e["amount"]
        # 同じ画像の行（1枚のレシートの税率別内訳）は重複とみなさない
        dup.setdefault((e["d"], e["kind"], e["amount"], e["store"]), []).append(e)

    def line(label: str, g: dict, **extra) -> dict:
        return {"label": label, "amounts": g["amounts"], "total": sum(g["amounts"]), "no_evidence": g["no_evidence"], **extra}

    def pick(section: str) -> list[tuple[str, dict]]:
        return [(k[1], g) for k, g in groups.items() if k[0] == section]

    customers = sorted(pick("sales"), key=lambda kv: (-sum(kv[1]["amounts"]), kv[0]))
    sales = [line(k, g) for k, g in customers[:TOP_CUSTOMERS]]
    if rest := customers[TOP_CUSTOMERS:]:
        sales.append(line(OTHER_CUSTOMERS, {f: [sum(g[f][i] for _, g in rest) for i in range(12)]
                                            for f in ("amounts", "no_evidence")}))
    ap = store.get_apportionments(user_id)
    rank = {c: i for i, c in enumerate(order)}

    def expense_lines(section: str) -> list[dict]:
        out = []
        for k, g in sorted(pick(section), key=lambda kv: (rank.get(kv[0], len(order)), kv[0])):
            pct = ap.get(k, 100)
            if pct != 100:
                g = {"amounts": apportion(g["amounts"], pct), "no_evidence": apportion(g["no_evidence"], pct)}
            out.append(line(k, g, business_pct=pct))
        return out

    outsourcing, expenses = expense_lines("outsourcing"), expense_lines("expenses")
    dep_m = depreciation_by_month(assets, months)
    if any(dep_m):
        expenses.append(line("減価償却費", {"amounts": dep_m, "no_evidence": [0] * 12}, business_pct=100))
    other = [line(k, g) for k, g in sorted(pick("other_income"))]

    def total(lines: list[dict]) -> list[int]:
        return [sum(x["amounts"][i] for x in lines) for i in range(12)]

    t = {"sales": total(sales), "outsourcing": total(outsourcing), "expenses": total(expenses), "other_income": total(other)}
    t["gross"] = [a - b for a, b in zip(t["sales"], t["outsourcing"])]
    t["operating"] = [a - b for a, b in zip(t["gross"], t["expenses"])]
    t["profit"] = [a + b for a, b in zip(t["operating"], t["other_income"])]

    dups = []
    for (d, kind, amount, shop), es in dup.items():
        images = [e["image_path"] for e in es if e.get("image_path")]
        if len(es) > 1 and not (len(images) == len(es) and len(set(images)) == 1):
            dups.append({"date": d, "kind": kind, "amount": amount, "store": shop, "count": len(es), "ids": [e["id"] for e in es]})
    open_bank = [b for b in bank if d0 <= b["d"] <= d1 and not b["entry_id"] and not b["invoice_no"] and b["status"] != "excluded"]
    b_in, b_out = [b for b in open_bank if b["amount"] > 0], [b for b in open_bank if b["amount"] < 0]
    res = {
        "start": months[0], "end": months[-1], "months": months, "fiscal_start_month": int(start[5:7]),
        "sales": sales, "outsourcing": outsourcing, "expenses": expenses, "other_income": other,
        "totals": {k: {"amounts": v, "total": sum(v)} for k, v in t.items()},
        "checks": {
            "no_evidence": {"count": missing_n, "amount": missing_amt},
            "bank_in": {"count": len(b_in), "amount": sum(b["amount"] for b in b_in)},
            "bank_out": {"count": len(b_out), "amount": -sum(b["amount"] for b in b_out)},
            "bank_rows": [{"id": b["id"], "date": b["d"], "description": b["description"], "amount": b["amount"]} for b in open_bank[:MAX_LIST]],
            "duplicates": {"count": len(dups), "rows": dups[:MAX_LIST]},
            "empty_months": [m for i, m in enumerate(months) if m <= store.today().strftime("%Y-%m")
                             and not any(t[k][i] for k in ("sales", "outsourcing", "expenses", "other_income"))],
        },
        "note": NOTE,
    }
    return res, rows


# ---------------------------------------------------------------- Excel
def render_xlsx(res: dict, rows: list[dict], profile: dict) -> bytes:
    """Excel（3シート）。値は出力時点の確定値（プレビューでも表示されるよう数式は使わない）。"""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter as col

    F = lambda **k: Font(name="Arial", size=k.pop("size", 10), **k)  # noqa: E731
    navy, pale = PatternFill("solid", fgColor="1E293B"), PatternFill("solid", fgColor="E2E8F0")
    yellow, thin = PatternFill("solid", fgColor="FFF2CC"), Side(style="thin", color="CBD5E1")
    NUM = '#,##0;[Red]-#,##0;"-"'
    wb = openpyxl.Workbook()

    def put(ws, r, c, v, *, font=None, fill=None, fmt=None):
        cell = ws.cell(r, c, v)
        if isinstance(v, str):
            cell.data_type = "s"  # 取引先名などの「=…」を数式として実行させない
        cell.font = font or F()
        if fill:
            cell.fill = fill
        if fmt:
            cell.number_format = fmt
        return cell

    def sheet(ws, title, heads, widths, head_row=3):
        put(ws, 1, 1, title, font=F(size=14, bold=True, color="1E293B"))
        for i, (h, w) in enumerate(zip(heads, widths), 1):
            put(ws, head_row, i, h, font=F(bold=True, color="FFFFFF"), fill=navy).alignment = Alignment(horizontal="center")
            ws.column_dimensions[col(i)].width = w
        ws.sheet_view.showGridLines = False
        ws.page_setup.orientation, ws.page_setup.paperSize = "landscape", 9
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.print_title_rows = f"{head_row}:{head_row}"

    # 1) 月次損益計算書
    ws = wb.active
    ws.title = "月次損益計算書"
    sheet(ws, "月次損益計算書", ["科目", *[f"{int(m[5:])}月" for m in res["months"]], "年間合計", "売上比"], [30] + [12] * 12 + [14, 9], 4)
    put(ws, 2, 1, f"{profile.get('business_name') or '（事業者名未設定）'}　{res['start'].replace('-', '年')}月〜{res['end'].replace('-', '年')}月（税込・円）")
    put(ws, 3, 1, "黄色 = 領収書・通帳などの証憑と結び付いていない金額を含む月", font=F(size=9), fill=yellow)
    sales_total = res["totals"]["sales"]["total"]
    r = 5

    def write(label, amounts, total, no_ev=None, bold=False):
        nonlocal r
        fill = pale if bold else None
        put(ws, r, 1, label if bold else f"　{label}", font=F(bold=bold), fill=fill)
        for i, v in enumerate(amounts):
            put(ws, r, 2 + i, v, font=F(bold=bold), fill=yellow if no_ev and no_ev[i] else fill, fmt=NUM)
        put(ws, r, 14, total, font=F(bold=True), fill=fill, fmt=NUM)
        put(ws, r, 15, total / sales_total if sales_total else 0, font=F(size=9), fill=fill, fmt="0.0%")
        for c in range(1, 16):
            ws.cell(r, c).border = Border(bottom=thin)
        r += 1

    def head(label):
        nonlocal r
        put(ws, r, 1, label, font=F(bold=True, color="475569"))
        r += 1

    T = res["totals"]
    for title, key, total_label in (("売上高", "sales", "売上高 合計"), ("外注工賃", "outsourcing", "外注工賃 合計"),
                                    ("販売費及び一般管理費", "expenses", "販管費 合計"), ("売上以外の収入", "other_income", "売上以外の収入 合計")):
        if res[key] or key in ("sales", "expenses"):
            head(title)
            for x in res[key]:
                pct = x.get("business_pct", 100)
                write(x["label"] + (f"（事業割合 {pct}%）" if pct != 100 else ""), x["amounts"], x["total"], x["no_evidence"])
            write(total_label, T[key]["amounts"], T[key]["total"], bold=True)
        if key == "outsourcing" and res[key]:
            write("外注工賃差引後の利益", T["gross"]["amounts"], T["gross"]["total"], bold=True)
        if key == "expenses":
            write("営業利益", T["operating"]["amounts"], T["operating"]["total"], bold=True)
    write("利益", T["profit"]["amounts"], T["profit"]["total"], bold=True)
    put(ws, r + 1, 1, res["note"], font=F(size=9, color="64748B"))
    ws.freeze_panes = "B5"

    # 2) 確認が必要な点
    ck = res["checks"]
    w2 = wb.create_sheet("確認が必要な点")
    sheet(w2, "確認が必要な点", ["項目", "件数", "金額（円）", "内容"], [34, 9, 16, 80])
    q = 4
    for label, n, amt, why in (
        ("証憑のない経費", ck["no_evidence"]["count"], ck["no_evidence"]["amount"], "領収書の画像か通帳の明細と結び付いていません。領収書を保管しているか確認してください。"),
        ("帳簿に入れていない入金", ck["bank_in"]["count"], ck["bank_in"]["amount"], "売上の記帳もれの可能性があります。「通帳の確認」で記帳するか、記帳しないを選んでください。"),
        ("帳簿に入れていない出金", ck["bank_out"]["count"], ck["bank_out"]["amount"], "経費の記帳もれの可能性があります。「通帳の確認」で確認してください。"),
        ("重複の可能性がある記録", ck["duplicates"]["count"], None, "同じ日・同じ取引先・同じ金額の記録です。同じ領収書を2回入れていないか確認してください。"),
        ("記録がない月", len(ck["empty_months"]), None, "、".join(ck["empty_months"]) or "ありません"),
    ):
        for c, v in enumerate((label, n, amt, why), 1):
            put(w2, q, c, v, fmt="#,##0" if c in (2, 3) else None)
        q += 1
    q += 1
    put(w2, q, 1, "重複の可能性がある記録", font=F(bold=True)); q += 1
    for x in ck["duplicates"]["rows"]:
        for c, v in enumerate((x["store"], x["count"], x["amount"], x["date"]), 1):
            put(w2, q, c, v, fmt="#,##0" if c in (2, 3) else None)
        q += 1
    q += 1
    put(w2, q, 1, "帳簿に入れていない入出金", font=F(bold=True)); q += 1
    for x in ck["bank_rows"]:
        for c, v in enumerate((x["description"], None, x["amount"], x["date"]), 1):
            put(w2, q, c, v, fmt=NUM if c == 3 else None)
        q += 1

    # 3) 仕訳明細
    w3 = wb.create_sheet("仕訳明細")
    sheet(w3, "仕訳明細", ["日付", "取引先", "収入", "支出", "勘定科目", "税率", "登録番号", "証憑"], [12, 34, 14, 14, 18, 8, 18, 10])
    for i, e in enumerate(rows, 4):
        inc = e["kind"] == "inc"
        vals = (date.fromisoformat(e["d"]), e["store"], e["amount"] if inc else None, None if inc else e["amount"], e["category"],
                f"{e['rate']}%" if e["rate"] else "対象外", e.get("invoice_no") or "", "あり" if e["evidence"] else "なし")
        for c, v in enumerate(vals, 1):
            put(w3, i, c, v, font=F(size=9), fmt="yyyy-mm-dd" if c == 1 else "#,##0" if c in (3, 4) else None)
    w3.freeze_panes = "A4"
    w3.auto_filter.ref = f"A3:H{max(3, 3 + len(rows))}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
