"""
てがる会計 LINE Bot — LINE Messaging API webhook sunucusu.

Akış:
  LINE kullanıcısı mesaj / fiş fotoğrafı gönderir
  → /callback (imza doğrulanır, 200 hemen döner)
  → arka planda: metin ise parser, fotoğraf ise OCR ile fiş okuma
    (OCR LINE_REPLY_WAIT_SEC (8 sn) içinde bitmezse önce 「読み取り中」 reply, sonuç push)
  → SQLite'a kayıt → LINE'a hızlı yanıt butonlu cevap

Çalıştırma:  uvicorn app:app --host 0.0.0.0 --port 8000
"""
import base64
import hashlib
import hmac
import json
import os
import re
from datetime import date, datetime, timezone, timedelta

import httpx
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

from parser import parse_text
from security import SecurityHeadersMiddleware, cors_origins
from tax.consumption import input_credit_ratio
from timing import SlowRequestMiddleware

# .strip(): panele telefondan yapıştırılan değerin sonundaki boşluk/satır sonu imzayı bozmasın
CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "").strip()
CHANNEL_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
OCR_MODEL = os.environ.get("OCR_MODEL", "claude-sonnet-5-5")
# Fiş okuma motoru: "tesseract" (varsayılan, yapay zekâsız) | "claude" | "auto" (tesseract, olmazsa claude)
OCR_ENGINE = os.environ.get("OCR_ENGINE", "tesseract").lower()

JST = timezone(timedelta(hours=9))
LINE_API = "https://api.line.me/v2/bot"
LINE_DATA_API = "https://api-data.line.me/v2/bot"

app = FastAPI(title="Tegaru Kaikei API")
# T-048b: CORS "*" yerine PANEL_URL (+ localhost) — security.cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-Admin-Key"],
    expose_headers=["Content-Disposition", "Retry-After"],
    max_age=600,
)
# En dışta: CORS ön kontrol yanıtları dahil tüm yanıtlara güvenlik başlıkları
app.add_middleware(SecurityHeadersMiddleware)
# T-019: > 1 sn süren istekleri rota şablonuyla log'a yaz (gerçek yol/kişisel veri yok)
app.add_middleware(SlowRequestMiddleware)


# ---------------------------------------------------------------- DB (store.py)
from store import MAX_ENTRY_AMOUNT, add_entry, get_lang, init_db, issue_token, last_entry, last_receipt_entries, month_summary, set_lang, undo_last, update_entry  # noqa: E402
import i18n  # noqa: E402
from api import CATEGORIES, rate_for_category, router as api_router  # noqa: E402

init_db()

import ai_usage  # noqa: E402
import companies  # noqa: E402
import store as _store  # noqa: E402  (fonksiyon içindeki `store` yerel adıyla çakışmasın)
import passbook  # noqa: E402  (T-062: 通帳)
import slips  # noqa: E402  (T-060: 仕切書)
import storage  # noqa: E402  (T-011: fiş görselleri local | S3/R2)

if _storage_warning := storage.startup_warning():
    print(_storage_warning)

app.include_router(api_router)


# ---------------------------------------------------------------- LINE helpers
def verify_signature(body: bytes, signature: str) -> bool:
    mac = hmac.new(CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(mac), (signature or "").encode())


def quick_reply(*labels: str) -> dict:
    items = []
    for lb in labels:
        if lb == "📷 レシート":
            items.append({"type": "action", "action": {"type": "camera", "label": lb}})
        else:
            items.append({"type": "action", "action": {"type": "message", "label": lb, "text": lb}})
    return {"items": items}


def text_msg(text: str, qr: dict | None = None) -> dict:
    m = {"type": "text", "text": text}
    if qr:
        m["quickReply"] = qr
    return m


async def reply(token: str, messages: list[dict]):
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(
            f"{LINE_API}/message/reply",
            headers={"Authorization": f"Bearer {CHANNEL_TOKEN}"},
            json={"replyToken": token, "messages": messages[:5]},
        )
        if r.status_code != 200:
            print("LINE reply error", r.status_code, r.text)


async def push(user_id: str, messages: list[dict]):
    """reply token kullanılamadığında (uzun OCR) sonucu push ile gönder."""
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(
            f"{LINE_API}/message/push",
            headers={"Authorization": f"Bearer {CHANNEL_TOKEN}"},
            json={"to": user_id, "messages": messages[:5]},
        )
        if r.status_code != 200:
            print("LINE push error", r.status_code, r.text)


async def get_image(message_id: str) -> bytes:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(
            f"{LINE_DATA_API}/message/{message_id}/content",
            headers={"Authorization": f"Bearer {CHANNEL_TOKEN}"},
        )
        r.raise_for_status()
        return r.content


def yen(n: int) -> str:
    return f"¥{n:,}"


def saved_text(e: dict) -> str:
    if e.get("invoice_no"):
        inv = f"登録番号 {e['invoice_no']}"
    elif e.get("kind") == "inc":
        inv = ""
    else:
        ratio = input_credit_ratio(date.fromisoformat(e["date"]), qualified=False)
        inv = f"⚠️ 登録番号なし（仕入税額控除{ratio}%）"
    return (f"登録しました ✅\n"
            f"{e['store']}  {yen(int(e['amount']))}\n"
            f"{e['category']}・税率{e['rate']}%・{e['date']}\n" + (f"{inv}\n" if inv else "") + "\n"
            f"間違っていたら「取消」を押してください")


def _as_entry(row: dict) -> dict:
    """DB satırı → saved_text'in beklediği biçim."""
    return {"store": row["store"], "amount": row["amount"], "category": row["category"], "rate": row["rate"],
            "date": row["d"], "kind": row["kind"], "invoice_no": row["invoice_no"]}


# ---------------------------------------------------------------- OCR (Claude)
OCR_PROMPT = """これは日本のレシートまたは領収書の画像です。次のJSONだけを返してください（説明文なし）:
{"date":"YYYY-MM-DD","store":"店名",
 "total":税込合計の整数,
 "total10":10%対象の税込合計（無ければ0）,
 "total8":8%（軽減税率・※印）対象の税込合計（無ければ0）,
 "invoice_no":"T+13桁の登録番号。無ければ空文字",
 "category":"旅費交通費|消耗品費|会議費|接待交際費|通信費|地代家賃|水道光熱費|外注工賃|新聞図書費|雑費 のどれか"}
税率ごとの内訳が印字されていない場合は total10 または total8 のどちらかに total を入れてください。
読み取れない場合は {"error":"理由"} を返してください。"""


def normalize_ocr(data: dict) -> list[dict] | dict:
    """OCR JSON → 1件または税率ごとに分けた複数の帳簿レコード。エラーは {"error": ...}。"""
    if "error" in data:
        partial = {k: data[k] for k in ("date", "store", "invoice_no") if data.get(k)}
        return {"error": str(data["error"])[:100], "partial": partial}
    try:
        total = int(data.get("total") or data.get("amount") or 0)
        t10 = int(data.get("total10") or 0)
        t8 = int(data.get("total8") or 0)
    except (TypeError, ValueError):
        return {"error": "金額を読み取れません"}
    checks: list[str] = []   # T-024: düşük güvenli alanlar → LINE'da 「確認」 özeti
    if t10 + t8 == 0:
        if "rate" not in data:
            checks.append("rate")   # 税率の内訳なし → 10% と推定
        t10 = total if int(data.get("rate", 10)) != 8 else 0
        t8 = total if int(data.get("rate", 10)) == 8 else 0
    elif data.get("rate_breakdown_found") is False:
        checks.append("rate")
    if t10 < 0 or t8 < 0 or t10 + t8 <= 0:
        return {"error": "金額を読み取れません"}
    inv = str(data.get("invoice_no", "")).replace("-", "").replace(" ", "").strip()
    d = str(data.get("date") or "")
    try:
        date.fromisoformat(d)
    except ValueError:
        d = datetime.now(JST).date().isoformat()
        checks.insert(0, "date")
    if data.get("date_found") is False and "date" not in checks:
        checks.insert(0, "date")
    cat = data.get("category") if data.get("category") in EXP_CATEGORIES else "雑費"
    base = {"date": d, "kind": "exp", "store": str(data.get("store") or "(店名不明)")[:60],
            "category": cat, "invoice_no": inv if re.fullmatch(r"T\d{13}", inv) else ""}
    if checks:
        base["needs_check"] = checks   # add_entry bu anahtarı yok sayar; panel API'si de görür
    out = [{**base, "amount": a, "rate": r} for r, a in ((10, t10), (8, t8)) if a > 0]
    return out


async def ocr_receipt_claude(img: bytes) -> list[dict] | dict:
    img = ai_usage.shrink(img, "receipt")   # 長辺 1600px（トークン = 料金を抑える）
    media = "image/png" if img[:8].startswith(b"\x89PNG") else "image/jpeg"
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={
                "model": OCR_MODEL,
                "max_tokens": 500,
                "messages": [{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": media,
                                                 "data": base64.b64encode(img).decode()}},
                    {"type": "text", "text": OCR_PROMPT},
                ]}],
            },
        )
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json()["content"])
        ai_usage.record("receipt", r.json().get("usage"))
    m = re.search(r"\{.*\}", text, re.S)
    try:
        data = json.loads(m.group(0)) if m else {"error": "JSONなし"}
    except json.JSONDecodeError:
        data = {"error": "JSON不正"}
    return normalize_ocr(data)


async def ocr_receipt_tesseract(img: bytes) -> list[dict] | dict:
    """Yapay zekâsız: Tesseract OCR + kural tabanlı ayrıştırıcı (receipt_ocr.py)."""
    import asyncio

    import receipt_ocr

    data = await asyncio.to_thread(receipt_ocr.read_receipt, img, datetime.now(JST).date())
    raw = data.pop("_raw_text", "")
    if "error" in data and slips.looks_like_slip(raw):
        return {"slip": True, "error": "仕切書"}   # T-060: レシートでなく仕切書 → 確認キューへ
    return normalize_ocr(data)


async def ocr_receipt(img: bytes, reader: str = "") -> list[dict] | dict:
    """reader: 利用者の選択（'' = サーバー既定 OCR_ENGINE / ocr / ai / auto）。AI はキーがあるときのみ。"""
    import receipt_ocr

    engine = {"ocr": "tesseract", "ai": "claude", "auto": "auto"}.get(reader, OCR_ENGINE)
    if engine in ("claude", "auto") and not ANTHROPIC_KEY:
        engine = "tesseract"
    if engine == "claude":
        if not ANTHROPIC_KEY:
            return {"error": "AI読取が未設定です"}
        return await ocr_receipt_claude(img)
    if not receipt_ocr.available():
        if engine == "auto" and ANTHROPIC_KEY:
            return await ocr_receipt_claude(img)
        return {"error": "OCRエンジンが利用できません"}
    result = await ocr_receipt_tesseract(img)
    if isinstance(result, dict) and not result.get("slip") and engine == "auto" and ANTHROPIC_KEY:
        return await ocr_receipt_claude(img)  # kural tabanlı okuma başarısızsa AI yedeği
    return result


# ---------------------------------------------------------------- handlers
QR_AFTER_SAVE = ("取消", "科目変更", "税率8%", "税率10%", "合計", "📷 レシート")
EXP_CATEGORIES = tuple(c for c in CATEGORIES if c != "売上高")
# LINE の quickReply は13個まで。ボタンにない科目は「科目:車両費」と文字で送る（T-083）
QUICK_CATEGORIES = ("旅費交通費", "消耗品費", "会議費", "接待交際費", "通信費", "地代家賃", "水道光熱費",
                    "外注工賃", "車両費", "燃料費", "廃棄物処分費", "支払手数料", "雑費")
HELP = i18n.HELP_JA  # tek kaynak: çeviri bu metni anahtar olarak kullanır


Options = list[tuple[str, str]]  # (buton etiketi, gönderilecek metin)
CAMERA = "📷 レシート"


def opts(*labels: str) -> Options:
    return [(lb, lb) for lb in labels]


def respond(user_id: str, text: str, source: str = "LINE") -> tuple[str, Options]:
    """Kanaldan bağımsız sohbet çekirdeği (LINE, WhatsApp). Yanıt metni + hızlı yanıt seçenekleri döner.
    T-047c: kullanıcının dili (ja/tr/en) — yerel komutlar Japoncaya çevrilir, yanıt kullanıcının diline çevrilir."""
    is_lang, chosen = i18n.parse_lang_command(text)
    if is_lang:
        if chosen is None:
            return i18n.lang_prompt(get_lang(user_id)), i18n.lang_options()
        set_lang(user_id, chosen)
        return localize(chosen, i18n.lang_set_text(chosen) + "\n\n" + HELP, opts(CAMERA, "合計"))
    lang = get_lang(user_id)
    if source == "LINE" and (company_reply := _company_command(user_id, i18n.normalize(text.strip()))):
        return localize(lang, *company_reply)
    ledger = companies.line_target(user_id) if source == "LINE" else user_id
    msg, options = _respond_ja(ledger, i18n.normalize(text.strip()), source)
    return localize(lang, _company_prefix(user_id, ledger) + msg, options)


COMPANY_CMD = re.compile(r"^(会社|事業所|会社切替|şirket|sirket|company)(?:[:：\s]+(\d{1,3}))?$", re.I)


def _company_command(line_user_id: str, t: str) -> tuple[str, Options] | None:
    """「会社」→ 一覧、「会社:2」→ LINE の記録先を2番目の事業所に。"""
    m = COMPANY_CMD.match(t)
    if not m:
        return None
    lst = companies.line_companies(line_user_id)
    current = companies.line_target(line_user_id)
    if m.group(2):
        i = int(m.group(2)) - 1
        if not 0 <= i < len(lst):
            return "その番号の事業所はありません。", []
        c = companies.set_line_target(line_user_id, lst[i]["user_id"])
        return f"記録先を「{c['business_name']}」に切り替えました。", opts(CAMERA, "合計")
    if len(lst) == 1:
        return ("事業所は1つです。事業所を追加するには、パネルの右上のメニューから「事業所を追加」を選んでください。"), []
    lines = "\n".join(f"{n}. {c['business_name']}" + ("（記録先）" if c["user_id"] == current else "")
                      for n, c in enumerate(lst, 1))
    return f"記録先の事業所を選んでください\n{lines}", [(c["business_name"][:20], f"会社:{n}") for n, c in enumerate(lst[:13], 1)]


def _company_prefix(line_user_id: str, ledger: str) -> str:
    if ledger == line_user_id:
        return ""
    name = (store_get_profile(ledger).get("business_name") or "").strip()
    return f"［{name}］\n" if name else ""


def store_get_profile(user_id: str) -> dict:
    try:
        return _store.get_profile(user_id)
    except Exception:  # noqa: BLE001
        return {}


def localize(lang: str, msg: str, options: Options) -> tuple[str, Options]:
    return i18n.text(lang, msg), i18n.options(lang, options, CAMERA)


def _respond_ja(user_id: str, t: str, source: str) -> tuple[str, Options]:
    m_reader = re.match(r"^(読取設定|読み取り設定|okuma ayarı|okuma ayari|ocr ayarı|reading)(?:[:：\s]+(ocr|ai|auto|自動))?$", t, re.I)
    if m_reader:
        if m_reader.group(2):
            choice = {"自動": "auto"}.get(m_reader.group(2), m_reader.group(2).lower())
            if choice in ("ai", "auto") and not ANTHROPIC_KEY:
                return "AI 読み取りはまだ設定されていません（管理者に連絡してください）。", []
            _store.set_receipt_reader(user_id, choice)
            label = {"ocr": "OCR（無料）", "ai": "AI", "auto": "自動（OCR → 読めなければ AI）"}[choice]
            return f"レシートの読み取り方法を「{label}」にしました。", opts(CAMERA)
        per = ai_usage.per_unit_jpy(user_id)["receipt"]["jpy"]
        cur = _store.get_receipt_reader(user_id) or ("ai" if OCR_ENGINE == "claude" else "auto" if OCR_ENGINE == "auto" else "ocr")
        return (f"レシートの読み取り方法を選んでください（現在: {cur}）\n"
                f"・OCR: 無料（印字のレシート向け）\n・AI: 約{per:.1f}円/枚（手書き・かすれにも強い）\n"
                f"・自動: まず OCR、読めなかったときだけ AI（読めなかった分だけ約{per:.1f}円）"), \
            [("OCR（無料）", "読取設定 ocr"), (f"AI 約{per:.0f}円", "読取設定 ai"), ("自動", "読取設定 auto")]
    if t.lower() in ("通帳", "通帳取込", "banka defteri", "banka", "passbook", "bankbook"):
        passbook.start_mode(user_id)
        return ("通帳のページを1枚ずつ撮影して送ってください（PDF ファイルでも可）。\n"
                "これから30分間、送られた写真は通帳として読み取ります。"), opts(CAMERA)
    if t.lower() in ("仕切書", "仕切", "伝票", "hurda fişi", "hurda", "slip", "scrap slip"):
        slips.start_mode(user_id)
        return ("仕切書の写真を送ってください。\nこれから30分間、送られた写真は仕切書として確認待ちに入ります。"), opts(CAMERA)
    if re.match(r"^(取消|取り消し|iptal)", t):
        row = undo_last(user_id)
        msg = f"「{row['store']} {yen(row['amount'])}」を取り消しました" if row else "取り消す記録がありません"
        return msg, opts("合計", CAMERA)
    if t == "科目変更":
        last = last_entry(user_id)
        if not last:
            return "変更する記録がありません", []
        return (f"「{last['store']} {yen(last['amount'])}」の勘定科目を選んでください\n"
                "ボタンにない科目は「科目:修繕費」のように送ってください。",
                [(c, f"科目:{c}") for c in QUICK_CATEGORIES])
    m = re.match(r"^科目[:：](.+)$", t)
    if m:
        cat = m.group(1).strip()
        last = last_entry(user_id)
        if not last or last["kind"] != "exp" or cat not in EXP_CATEGORIES:
            return "変更できませんでした（経費の記録と一覧の科目のみ変更できます）", []
        e = update_entry(user_id, last["id"], actor="LINE", category=cat,
                         rate=rate_for_category(cat, last["category"], int(last["rate"])))
        return saved_text(_as_entry(e)).replace("登録しました", "変更しました"), opts(*QR_AFTER_SAVE)
    m = re.match(r"^税率\s*(8|10)\s*[%％]$", t)
    if m:
        last = last_entry(user_id)
        if not last:
            return "変更する記録がありません", []
        e = update_entry(user_id, last["id"], actor="LINE", rate=int(m.group(1)))
        return saved_text(_as_entry(e)).replace("登録しました", "変更しました"), opts(*QR_AFTER_SAVE)
    if t == "確認":
        return (CHECK_OK_TEXT if last_entry(user_id) else "確認する記録がありません"), opts("合計", CAMERA)
    m = DATE_CMD.match(t)
    if m:
        return _change_date(user_id, m.group(1))
    if re.match(r"^(合計|今月|集計)", t):
        inc, exp = month_summary(user_id)
        return f"今月の集計\n売上 {yen(inc)}\n経費 {yen(exp)}\n差引 {yen(inc - exp)}", opts(CAMERA)
    if t in ("レシートを送る", CAMERA):
        return "下のボタンでレシートを撮影するか、写真を送ってください。", opts(CAMERA)
    if re.match(r"^(パネル|ウェブ|web|panel)$", t, re.I):
        tok = issue_token(user_id, f"{source.lower()}-panel")
        base = os.environ.get("PANEL_URL", "")
        link = f"{base}/connect#{tok}" if base else ""
        return ("ウェブ管理画面の接続コードです（他人に見せないでください）:\n" + tok
                + (f"\n\nこちらから開けます:\n{link}" if link else "")), []
    if re.match(r"^(ヘルプ|使い方|help)", t, re.I):
        return HELP, opts(CAMERA, "合計")

    e = parse_text(t, datetime.now(JST).date())
    if not e:
        return "金額が見つかりませんでした。\n" + HELP, []
    if int(e["amount"]) >= MAX_ENTRY_AMOUNT:
        return TOO_LARGE, []
    if e.get("kind") == "exp" and (notice := limit_notice(user_id)):
        return notice, opts("合計")
    add_entry(user_id, e, source=source)
    return saved_text(e), opts(*QR_AFTER_SAVE)


DATE_CMD = re.compile(r"^日付\s*[:：\s]\s*(\S+)$")


def parse_date_arg(v: str, today: date) -> date | None:
    """「今日 / 昨日 / 一昨日」「2026-11-03」「2026/11/3」「11/3」「11月3日」 → tarih. Gelecek tarih → None."""
    rel = {"今日": 0, "昨日": 1, "一昨日": 2, "おととい": 2}
    if v in rel:
        return today - timedelta(days=rel[v])
    m = re.fullmatch(r"(?:(\d{4})[-/.年])?(\d{1,2})[-/.月](\d{1,2})日?", v)
    if not m:
        return None
    y = int(m.group(1)) if m.group(1) else today.year
    try:
        d = date(y, int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if not m.group(1) and d > today:   # 年なしで未来 → 去年（1月に12月のレシート）
        try:
            d = date(y - 1, d.month, d.day)
        except ValueError:
            return None
    return d if d <= today else None


def _change_date(user_id: str, arg: str) -> tuple[str, Options]:
    """直前のレシート（同じ画像の税率別レコードはまとめて）の日付を変更。"""
    d = parse_date_arg(arg, datetime.now(JST).date())
    if d is None:
        return "日付を読み取れませんでした。「日付 11/3」や「日付 2026-11-03」のように送ってください（未来の日付は不可）。", []
    rows = last_receipt_entries(user_id)
    if not rows:
        return "変更する記録がありません", []
    for r in rows:
        e = update_entry(user_id, r["id"], actor="LINE", d=d.isoformat())
    if len(rows) == 1:
        return saved_text(_as_entry(e)).replace("登録しました", "変更しました"), opts(*QR_AFTER_SAVE)
    return f"日付を変更しました：{d.isoformat()}\n{rows[0]['store']}（{len(rows)}件をまとめて変更）", opts("取消", "合計", CAMERA)


TOO_LARGE = "金額が大きすぎます。1件20億円未満で入力してください。"


def limit_notice(user_id: str) -> str | None:
    """Plan sınırı (T-042b): yeni 経費 kaydından önce. Aşıldıysa kaydetmeden gösterilecek Japonca metin."""
    import billing

    try:
        billing.check_limit(user_id, "receipts")
    except billing.LimitExceeded as ex:
        base = os.environ.get("PANEL_URL", "").rstrip("/")
        link = f"\n\nプランの確認・変更はこちら:\n{base}/billing/" if base else "\n\n「パネル」と送るとウェブ管理画面からプランを変更できます。"
        return f"{ex}\n今回の内容は記録されていません。{link}"
    return None


def to_line(msg: str, options: Options) -> dict:
    items = []
    for label, send in options[:13]:
        if send == CAMERA:
            items.append({"type": "action", "action": {"type": "camera", "label": label}})
        else:
            items.append({"type": "action", "action": {"type": "message", "label": label[:20], "text": send}})
    return text_msg(msg, {"items": items} if items else None)


async def handle_text(user_id: str, token: str, text: str):
    await reply(token, [to_line(*respond(user_id, text, "LINE"))])


READING_TEXT = "レシートを読み取り中です…\n結果はこのあと届きます（少しお待ちください）。"
IMAGE_FAIL_TEXT = "画像を読み取れませんでした。もう一度送るか「店名 金額」で入力してください。"


async def process_image(user_id: str, img: bytes, ref: str, source: str) -> tuple[str, Options]:
    """Fiş görseli → OCR → kayıt. Kanaldan bağımsız. Yanıt kullanıcının dilinde (T-047c)."""
    ledger = companies.line_target(user_id) if source == "LINE" else user_id
    msg, options = await _process_image_ja(ledger, img, ref, source)
    return localize(get_lang(user_id), _company_prefix(user_id, ledger) + msg, options)


async def receive_slip(user_id: str, img: bytes, ref: str, source: str, path: str = "") -> dict:
    """仕切書の画像を確認キューに追加。AI キーがあれば手書きの明細を読み取る（仕切書に限る）。"""
    if not path:
        safe = re.sub(r"[^A-Za-z0-9_-]", "", f"{user_id[-8:]}_{ref}")[:80] or "img"
        path = f"slips/{safe}.jpg"
        await storage.put(path, img, "image/jpeg")
    data, reader = {}, "manual"
    if ANTHROPIC_KEY:
        try:
            data, reader = await slips.ai_extract(img, ANTHROPIC_KEY, OCR_MODEL), "ai"
        except Exception as ex:  # noqa: BLE001  ağ / API hatası → elle girişe düş
            print("slip ai error", type(ex).__name__)
    return slips.create(user_id, data, image_path=path, source=source, reader=reader)


async def receive_passbook(user_id: str, data: bytes) -> tuple[str, Options]:
    if not ANTHROPIC_KEY:
        return "通帳の読み取りには AI の設定が必要です。管理者に連絡するか、ネットバンキングの CSV をパネルから取り込んでください。", []
    try:
        res = passbook.import_rows(user_id, await passbook.ai_read(data, ANTHROPIC_KEY, OCR_MODEL))
    except Exception as ex:  # noqa: BLE001
        print("passbook error", type(ex).__name__)
        return IMAGE_FAIL_TEXT, []
    return passbook.line_reply(res), opts("パネル")


async def _process_image_ja(user_id: str, img: bytes, ref: str, source: str) -> tuple[str, Options]:
    if notice := limit_notice(user_id):  # OCR'dan önce: sınır aşıldıysa görsel işlenmez/saklanmaz
        return notice, opts("合計")
    ai_usage.current_user.set(user_id)
    if (passbook.mode_active(user_id) and not slips.mode_active(user_id)) or img[:5] == b"%PDF-":
        return await receive_passbook(user_id, img)   # 通帳: 個人情報を含むため画像は保存しない
    try:
        safe = re.sub(r"[^A-Za-z0-9_-]", "", f"{user_id[-8:]}_{ref}")[:80] or "img"
        path = f"receipts/{safe}.jpg"
        await storage.put(path, img, "image/jpeg")
        if slips.mode_active(user_id):
            return slips.line_reply(await receive_slip(user_id, img, ref, source, path)), opts("パネル", "合計")
        reader = _store.get_receipt_reader(user_id)
        result = await (ocr_receipt(img, reader) if reader else ocr_receipt(img))
        if isinstance(result, dict) and result.get("slip"):
            return slips.line_reply(await receive_slip(user_id, img, ref, source, path)), opts("パネル", "合計")
    except Exception as ex:  # ağ / API hatası
        print("image error", type(ex).__name__)
        return IMAGE_FAIL_TEXT, []
    if isinstance(result, dict):
        p = result.get("partial") or {}
        got = "・".join(x for x in (p.get("date"), p.get("store"), p.get("invoice_no")) if x)
        hint = f"\n読み取れた項目: {got}" if got else ""
        store = p.get("store") or "店名"
        return (f"金額を読み取れませんでした（{result['error']}）。{hint}\n"
                f"「{store} 1234」のように金額を送ってください。\n"
                "手書きの仕切書なら「仕切書」と送ってから写真を送ってください。"), opts("仕切書")
    if any(int(e["amount"]) >= MAX_ENTRY_AMOUNT for e in result):
        return TOO_LARGE, []
    for e in result:
        add_entry(user_id, e, image_path=path, source=source)
    checks = result[0].get("needs_check") or []
    if len(result) == 1:
        msg, options = saved_text(result[0]), opts(*QR_AFTER_SAVE)
    else:
        lines = "\n".join(f"・{e['rate']}%対象 {yen(e['amount'])}" for e in result)
        head = saved_text(result[0]).split("\n")[0]
        msg = (f"{head}\n{result[0]['store']}（税率ごとに{len(result)}件に分けて記録）\n{lines}\n"
               f"{result[0]['category']}・{result[0]['date']}\n\n間違っていたら「取消」を押してください")
        options = opts("取消", "合計", CAMERA)
    if checks:
        return check_summary(msg, checks, result[0]["date"], multi=len(result) > 1)
    return msg, options


CHECK_DATE = "⚠️ 日付を読み取れなかったため、今日（{d}）の日付で記録しました。日付を確認してください。"
CHECK_DATE_HOW = "違う場合は「日付 11/3」のように送ってください。"
CHECK_RATE = "⚠️ 税率ごとの内訳を読み取れなかったため、推定で記録しました。税率を確認してください。"
CHECK_OK_TEXT = "確認しました ✅ この内容で記録しています。"


def check_summary(msg: str, checks: list[str], d: str, multi: bool = False) -> tuple[str, Options]:
    """T-024: düşük güvenli OCR sonucu → uyarı + 「確認」 ve hızlı düzeltme butonları."""
    notes, options = [], ["確認"]
    if "date" in checks:
        notes.append(CHECK_DATE.format(d=d) + "\n" + CHECK_DATE_HOW)
        options += ["日付:昨日", "日付:一昨日"]
    if "rate" in checks:
        notes.append(CHECK_RATE)
        if not multi:
            options += ["税率8%", "税率10%"]
    options += ["取消", "科目変更"] if not multi else ["取消"]
    return msg + "\n\n" + "\n".join(notes), opts(*options, CAMERA)


def reply_wait_seconds() -> float:
    """reply token ile sonucu beklemek için süre (sn). Aşılırsa önce 「読み取り中」, sonuç push ile."""
    try:
        return max(0.0, min(float(os.environ.get("LINE_REPLY_WAIT_SEC", "8")), 50.0))
    except ValueError:
        return 8.0


async def _image_result(user_id: str, message_id: str) -> dict:
    try:
        img = await get_image(message_id)
    except Exception as ex:
        print("LINE content error", type(ex).__name__)
        return text_msg(i18n.text(get_lang(user_id), "画像を取得できませんでした。もう一度送ってください。"))
    return to_line(*await process_image(user_id, img, message_id, "LINE"))


async def handle_image(user_id: str, token: str, message_id: str):
    """Fiş görseli. OCR (özellikle Render free planında) uzun sürebilir; reply token kısa ömürlü
    olduğundan `reply_wait_seconds()` içinde biterse sonuç reply ile (push kotası harcanmaz),
    bitmezse önce 「読み取り中」 reply edilir ve sonuç push mesajla gönderilir."""
    import asyncio
    task = asyncio.ensure_future(_image_result(user_id, message_id))
    try:
        msg = await asyncio.wait_for(asyncio.shield(task), timeout=reply_wait_seconds())
    except asyncio.TimeoutError:
        try:  # 「読み取り中」 reply ağ hatası sonucu (push) engellemesin
            await reply(token, [text_msg(i18n.text(get_lang(user_id), READING_TEXT))])
        except Exception as ex:
            print("LINE reply error", type(ex).__name__)
        try:
            msg = await task
        except Exception as ex:
            print("image task error", type(ex).__name__)
            msg = text_msg(i18n.text(get_lang(user_id), IMAGE_FAIL_TEXT))
        try:
            await push(user_id, [msg])
        except Exception as ex:
            print("LINE push error", type(ex).__name__)
        return
    except Exception as ex:
        print("image task error", type(ex).__name__)
        msg = text_msg(i18n.text(get_lang(user_id), IMAGE_FAIL_TEXT))
    await reply(token, [msg])


async def handle_event(ev: dict):
    user_id = ev.get("source", {}).get("userId", "")
    token = ev.get("replyToken")
    if ev["type"] == "follow":  # arkadaş ekledi
        return await reply(token, [to_line("てがる会計へようこそ！\n" + HELP, opts(CAMERA))])
    if ev["type"] != "message" or not user_id:
        return
    m = ev["message"]
    if m["type"] == "text":
        await handle_text(user_id, token, m["text"])
    elif m["type"] == "image" or (m["type"] == "file" and str(m.get("fileName", "")).lower().endswith(".pdf")):
        await handle_image(user_id, token, m["id"])   # PDF（通帳スキャン）も同じ経路
    else:
        await reply(token, [text_msg(i18n.text(get_lang(user_id), "テキストかレシート画像を送ってください。"))])


@app.post("/callback")
async def callback(request: Request, bg: BackgroundTasks,
                   x_line_signature: str = Header(default="")):
    body = await request.body()
    if not CHANNEL_SECRET:
        raise HTTPException(503, "LINE_CHANNEL_SECRET is not set")
    if not verify_signature(body, x_line_signature):
        raise HTTPException(400, "invalid signature")
    for ev in json.loads(body).get("events", []):
        bg.add_task(handle_event, ev)  # LINE'a hemen 200 dön, işlem arkada
    return PlainTextResponse("OK")


@app.get("/entries/{user_id}")
def entries(user_id: str, year: str | None = None, x_admin_key: str = Header(default="")):
    """Kayıt listesi (geçici: yalnızca ADMIN_KEY ile; tenant API'si T-005). `year` yoksa Asia/Tokyo'ya göre bu yıl."""
    if not ADMIN_KEY or not hmac.compare_digest(x_admin_key.encode(), ADMIN_KEY.encode()):
        raise HTTPException(401, "admin key required")
    if year is None:
        year = str(_store.today().year)
    if not re.fullmatch(r"\d{4}", year):
        raise HTTPException(400, "year must be YYYY")
    from store import entries_in_range
    return entries_in_range(user_id, f"{year}-01-01", f"{year}-12-31")


@app.get("/")
def health():
    return {"ok": True, "line_configured": bool(CHANNEL_SECRET and CHANNEL_TOKEN),
            # Kurulum teşhisi: değerin kendisi değil, yalnızca biçimi (secret = 32 hex, token ≈ 170 karakter)
            "line_secret_format_ok": bool(re.fullmatch(r"[0-9a-f]{32}", CHANNEL_SECRET)),
            "line_secret_len": len(CHANNEL_SECRET), "line_token_len": len(CHANNEL_TOKEN),
            "version": os.environ.get("RENDER_GIT_COMMIT", "")[:7],
            "ocr_configured": bool(ANTHROPIC_KEY), "ocr_engine": OCR_ENGINE,
            "tesseract": __import__("receipt_ocr").available()}


@app.on_event("shutdown")
def _close_db_pool() -> None:
    """T-019: PostgreSQL bağlantı havuzunu kapat (SQLite'ta havuz yok, bir şey yapmaz)."""
    _store.close_pool()


@app.on_event("startup")
async def _auto_richmenu() -> None:
    """LINE alt menüsünü (リッチメニュー) açılışta kendiliğinden kur: varsayılan menü yoksa oluşturur.
    Kapatmak için RICHMENU_AUTO=0. Hata sunucuyu durdurmaz, yalnızca log'a yazılır."""
    if not CHANNEL_TOKEN or os.environ.get("RICHMENU_AUTO", "1") == "0":
        return
    import asyncio

    async def run() -> None:
        try:
            from setup_richmenu import ensure_default
            with open(os.path.join(os.path.dirname(__file__), "richmenu.png"), "rb") as f:
                rid = await ensure_default(CHANNEL_TOKEN, f.read())
            print("richmenu:", f"created {rid}" if rid else "already set")
        except Exception as e:  # noqa: BLE001
            print("richmenu: auto setup failed:", type(e).__name__, e)

    asyncio.get_running_loop().create_task(run())


@app.post("/admin/richmenu")
async def admin_richmenu(x_admin_key: str = Header(default=""), key: str = ""):
    """Alttaki 3 butonlu menüyü kurar. Render'da kabuk olmadığı için HTTP ile çağrılır:
    curl -X POST -H "X-Admin-Key: <ADMIN_KEY>" "https://<adres>/admin/richmenu"
    `?key=` sorgusu geriye uyum için hâlâ kabul edilir ama anahtar erişim log'una düştüğü
    için kullanımdan kalktı (T-028); başlık verilmişse sorgu yok sayılır."""
    supplied = x_admin_key
    if not supplied and key:
        print("admin/richmenu: ?key= deprecated, use X-Admin-Key header")
        supplied = key
    if not ADMIN_KEY or not hmac.compare_digest(supplied.encode(), ADMIN_KEY.encode()):
        raise HTTPException(403, "bad key")
    from setup_richmenu import create_and_set
    with open(os.path.join(os.path.dirname(__file__), "richmenu.png"), "rb") as f:
        rid = await create_and_set(CHANNEL_TOKEN, f.read())
    return {"richMenuId": rid}


@app.get("/admin/config-check")
def admin_config_check(x_admin_key: str = Header(default="")):
    """T-078: canlıya alma kontrolü. Her ortam değişkeni için yalnızca girildi mi (true/false) + Q numarası;
    değer/uzunluk/önek asla dönmez. Yalnızca X-Admin-Key başlığı (sorgu dizesi kabul edilmez, T-028).
    curl -s -H "X-Admin-Key: $ADMIN_KEY" https://<adres>/admin/config-check   (docs/GO_LIVE.md)"""
    if not ADMIN_KEY or not hmac.compare_digest(x_admin_key.encode(), ADMIN_KEY.encode()):
        raise HTTPException(401, "admin key required")
    from fastapi.responses import JSONResponse
    import config_check
    return JSONResponse(config_check.report(), headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- WhatsApp
from whatsapp import router as wa_router  # noqa: E402

app.include_router(wa_router)
