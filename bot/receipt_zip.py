"""証憑 ZIP（T-085）— 1か月分の領収書画像を日付フォルダーに分け、内容がわかるファイル名で出力する。

フォルダー: 2027-01/2027-01-02-土/
ファイル名: 2027-01-02    0,002,914-福利厚生費-イオンスタイル.jpg（日付・金額・勘定科目・取引先）
1枚の画像に複数の記録（税率別の内訳）があるときは 1 ファイルにまとめ、金額は合計、科目は金額が最大のもの。
"""
from __future__ import annotations

import asyncio
import io
import re
import zipfile
from datetime import date

import storage
import store

MAX_IMAGES = 500
WEEKDAYS = "月火水木金土日"
_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class TooMany(Exception):
    pass


def safe(s: str, limit: int = 40) -> str:
    """Windows・macOS のファイル名に使えない文字と、パス区切りを除く。"""
    return (_BAD.sub("_", s).strip(" .")[:limit].rstrip(" .")) or "不明"


def folder(d: str) -> str:
    return f"{d[:7]}/{d}-{WEEKDAYS[date.fromisoformat(d).weekday()]}"


def file_stem(d: str, amount: int, category: str, shop: str) -> str:
    return f"{d}    {amount:09,}-{safe(category)}-{safe(shop)}"


def plan(rows: list[dict]) -> list[dict]:
    """画像ごとに 1 件: {path, dir, stem}。同名は -2, -3 … を付ける。"""
    by_img: dict[str, list[dict]] = {}
    for e in rows:
        if e.get("image_path"):
            by_img.setdefault(e["image_path"], []).append(e)
    used: set[str] = set()
    out = []
    for path, es in by_img.items():
        main = max(es, key=lambda e: e["amount"])
        base = f"{folder(main['d'])}/{file_stem(main['d'], sum(e['amount'] for e in es), main['category'], main['store'])}"
        name, n = base, 2
        while name in used:
            name = f"{base}-{n}"
            n += 1
        used.add(name)
        out.append({"path": path, "name": name})
    return out


def ext(data: bytes) -> str:
    return "png" if data.startswith(b"\x89PNG") else "pdf" if data.startswith(b"%PDF") else "jpg"


async def build(user_id: str, ym: str) -> tuple[bytes, int, int]:
    """(ZIP, 入れた枚数, 見つからなかった枚数)。"""
    rows = store.entries_in_range(user_id, f"{ym}-01", f"{ym}-31")
    items = plan(rows)
    if len(items) > MAX_IMAGES:
        raise TooMany(len(items))
    gate = asyncio.Semaphore(6)

    async def load(it: dict) -> bytes | None:
        async with gate:
            try:
                return await storage.get(it["path"])
            except storage.StorageError:
                return None

    datas = await asyncio.gather(*(load(it) for it in items))
    missing = [it["name"] for it, d in zip(items, datas) if not d]
    no_image = sum(1 for e in rows if e["kind"] == "exp" and not e.get("image_path"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for it, d in zip(items, datas):
            if d:
                z.writestr(f"{it['name']}.{ext(d)}", d)
        lines = [f"{ym} の領収書画像", f"入っている画像: {len(items) - len(missing)} 枚", f"画像のない経費の記録: {no_image} 件"]
        if missing:
            lines += ["", "見つからなかった画像（保存期間外または移行前）:", *missing]
        z.writestr("README.txt", ("\ufeff" + "\r\n".join(lines) + "\r\n").encode("utf-8"))
    return buf.getvalue(), len(items) - len(missing), len(missing)
