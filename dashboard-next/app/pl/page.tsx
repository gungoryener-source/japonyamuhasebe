"use client";

/** 月次損益 (T-084) — 科目 × 12か月の損益計算書、確認が必要な点、Excel 出力。領収書画像 ZIP (T-085) */
import { useEffect, useState } from "react";
import { Download, FileArchive } from "lucide-react";
import { api, saveBlob, todayJST, type ApiMonthlyLine, type ApiMonthlyPL } from "../lib/api";
import { AppShell, useShell } from "../components/shell";
import { Btn, Card, cx, Empty, selectCls, Stat, yen } from "../components/ui";
import { useLoad } from "../components/useLoad";
import { T } from "../lib/i18n";

const DEMO_START = "2026-04";

function monthsFrom(start: string): string[] {
  const [y, m] = start.split("-").map(Number);
  return Array.from({ length: 12 }, (_, i) => {
    const k = y * 12 + m - 1 + i;
    return `${Math.floor(k / 12)}-${String((k % 12) + 1).padStart(2, "0")}`;
  });
}

const line = (label: string, amounts: number[], no_evidence: number[] = amounts.map(() => 0)): ApiMonthlyLine =>
  ({ label, amounts, no_evidence, total: amounts.reduce((a, b) => a + b, 0) });
const sum = (ls: ApiMonthlyLine[]) => Array.from({ length: 12 }, (_, i) => ls.reduce((a, l) => a + l.amounts[i], 0));
const tot = (amounts: number[]) => ({ amounts, total: amounts.reduce((a, b) => a + b, 0) });
const pad = (v: number[]) => [0, ...v, 0, 0, 0, 0, 0];

const DEMO: ApiMonthlyPL = (() => {
  const sales = [line("株式会社サクラ製作所", pad([1_539_000, 1_746_000, 1_602_000, 1_444_500, 1_707_750, 1_912_500])), line("株式会社アオイ商事", pad([1_881_000, 2_134_000, 1_958_000, 1_765_500, 2_087_250, 2_337_500]))];
  const outsourcing = [line("外注工賃", pad([684_000, 780_000, 716_000, 736_000, 750_400, 728_000]))];
  const expenses = [
    line("地代家賃", pad([513_000, 585_000, 537_000, 552_000, 562_800, 546_000])),
    line("消耗品費", pad([136_800, 156_000, 143_200, 147_200, 150_080, 145_600]), pad([0, 156_000, 0, 0, 0, 0])),
    line("旅費交通費", pad([136_800, 156_000, 143_200, 147_200, 150_080, 145_600])),
  ];
  const s = sum(sales), o = sum(outsourcing), e = sum(expenses), zero = Array<number>(12).fill(0);
  const gross = s.map((v, i) => v - o[i]), operating = gross.map((v, i) => v - e[i]);
  const months = monthsFrom(DEMO_START);
  return {
    start: months[0], end: months[11], months, fiscal_start_month: 4, sales, outsourcing, expenses, other_income: [],
    totals: { sales: tot(s), outsourcing: tot(o), gross: tot(gross), expenses: tot(e), operating: tot(operating), other_income: tot(zero), profit: tot(operating) },
    checks: {
      no_evidence: { count: 1, amount: 156_000 }, bank_in: { count: 1, amount: 330_000 }, bank_out: { count: 0, amount: 0 },
      bank_rows: [{ id: 1, date: "2026-07-31", description: "フリコミ カ)アオイシヨウジ", amount: 330_000 }],
      duplicates: { count: 0, rows: [] }, empty_months: ["2026-04"],
    },
    note: "税込経理（消費税込みの金額）で集計しています。申告前に税理士・税務署に確認してください。",
  };
})();

export default function MonthlyPage() {
  return (
    <AppShell title="月次損益" en="Monthly P/L" sub="勘定科目ごとの月次損益計算書と、記帳もれ・証憑もれの確認">
      <Monthly />
    </AppShell>
  );
}

function Monthly() {
  const { mode, live, toast, canEdit } = useShell();
  const [start, setStart] = useState<string | undefined>(undefined); // undefined = 帳簿の会計年度（サーバーが決める）
  const { data, loading, error } = useLoad<ApiMonthlyPL>(mode, () => api.monthlyPl(start), DEMO, [start]);
  const [busy, setBusy] = useState("");
  const [zipMonth, setZipMonth] = useState("");
  useEffect(() => { setZipMonth((m) => (data.months.includes(m) ? m : data.months[0])); }, [data.months]);

  const fm = Number(data.start.slice(5, 7));
  const mm = String(fm).padStart(2, "0");
  const [ty, tm] = todayJST().split("-").map(Number);
  const current = live ? (tm >= fm ? ty : ty - 1) : 2026;
  const shown = Number(data.start.slice(0, 4));
  const years = live ? Array.from(new Set([current, current - 1, current - 2, current - 3, shown])).filter((y) => y >= 2023).sort((a, b) => b - a) : [2026];

  const fail = (e: unknown) => toast(T("出力に失敗しました: {a}", { a: e instanceof Error ? e.message : e }));
  const changeMonth = async (m: number) => {
    if (!live) return toast(T("会計年度の変更は帳簿に接続すると使えます"));
    setStart(`${tm >= m ? ty : ty - 1}-${String(m).padStart(2, "0")}`);
    if (!canEdit) return; // 閲覧者は表示だけ切り替える
    try { await api.fiscalStartPut(m); toast(T("会計年度の開始月を保存しました")); }
    catch (e) { toast(T("保存に失敗しました: {a}", { a: e instanceof Error ? e.message : e })); }
  };
  const excel = async () => {
    if (!live) return toast(T("Excel 出力は帳簿に接続すると使えます"));
    setBusy("xlsx");
    try { saveBlob(await api.monthlyPlXlsx(data.start), `月次損益計算書_${data.start}_${data.end}.xlsx`); } catch (e) { fail(e); } finally { setBusy(""); }
  };
  const zip = async () => {
    if (!live) return toast(T("画像の出力は帳簿に接続すると使えます"));
    setBusy("zip");
    try { saveBlob(await api.receiptsZip(zipMonth), `領収書_${zipMonth}.zip`); } catch (e) { fail(e); } finally { setBusy(""); }
  };

  const t = data.totals, ck = data.checks;
  const empty = [...data.sales, ...data.outsourcing, ...data.expenses, ...data.other_income].length === 0;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-bold text-slate-600">{T("会計年度")}</span>
        {years.map((y) => (
          <button key={y} type="button" onClick={() => setStart(`${y}-${mm}`)} disabled={loading} aria-pressed={shown === y}
            className={cx("rounded-full px-3 py-1 text-xs ring-1 ring-inset", shown === y ? "bg-navy text-white ring-navy" : "text-slate-500 ring-slate-200 hover:bg-slate-50")}>
            {T("{a}年{b}月〜", { a: y, b: fm })}
          </button>
        ))}
        <label className="flex items-center gap-1.5 text-xs text-slate-500">{T("開始月")}
          <select id="pl-start-month" value={fm} onChange={(e) => changeMonth(Number(e.target.value))} disabled={loading} className={cx(selectCls, "!h-8 !w-20")}>
            {Array.from({ length: 12 }, (_, i) => <option key={i} value={i + 1}>{T("{a}月", { a: i + 1 })}</option>)}
          </select>
        </label>
        <Btn kind="primary" onClick={excel} disabled={!!busy || loading} className="ml-auto"><Download size={13} />{T(busy === "xlsx" ? "作成中…" : "Excel 出力")}</Btn>
      </div>
      {error && <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-600">{T("損益を取得できませんでした: {a}", { a: error })}</p>}

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat label={T("売上高")} value={yen(t.sales.total)} tone="ok" />
        <Stat label={T("外注工賃")} value={yen(t.outsourcing.total)} />
        <Stat label={T("販管費")} value={yen(t.expenses.total)} />
        <Stat label={T("利益")} value={yen(t.profit.total)} tone={t.profit.total < 0 ? "bad" : undefined} />
      </div>

      <Card title="月次損益計算書" en="Monthly Statement" right={<span className="text-[11px] text-slate-400">{loading ? T("読み込み中…") : `${data.start.replace("-", "/")} – ${data.end.replace("-", "/")}`}</span>}>
        {empty ? <Empty>{T("この期間の記録はまだありません。")}</Empty> : (
          <div className="-mx-4 overflow-x-auto">
            <table className="w-full min-w-[1120px] text-[11px]">
              <thead>
                <tr className="border-y border-slate-100 bg-slate-50 text-[10px] text-slate-400">
                  <th className="sticky left-0 z-10 bg-slate-50 px-4 py-2 text-left font-medium">{T("科目")}</th>
                  {data.months.map((m) => <th key={m} className="px-1.5 py-2 text-right font-medium">{T("{a}月", { a: Number(m.slice(5)) })}</th>)}
                  <th className="px-2 py-2 text-right font-medium">{T("合計")}</th>
                  <th className="px-4 py-2 text-right font-medium">{T("売上比")}</th>
                </tr>
              </thead>
              <tbody>
                <Section label="売上高" lines={data.sales} base={t.sales.total} />
                <Total label="売上高 合計" v={t.sales} base={t.sales.total} />
                {data.outsourcing.length > 0 && <>
                  <Section lines={data.outsourcing} base={t.sales.total} />
                  <Total label="外注工賃差引後の利益" v={t.gross} base={t.sales.total} />
                </>}
                <Section label="販売費及び一般管理費" lines={data.expenses} base={t.sales.total} />
                <Total label="販管費 合計" v={t.expenses} base={t.sales.total} />
                <Total label="営業利益" v={t.operating} base={t.sales.total} />
                {data.other_income.length > 0 && <Section label="売上以外の収入" lines={data.other_income} base={t.sales.total} />}
                <Total label="利益" v={t.profit} base={t.sales.total} />
              </tbody>
            </table>
          </div>
        )}
        <p className="flex flex-wrap items-center gap-1.5 text-[11px] text-slate-500">
          <span className="inline-block h-3 w-5 rounded bg-amber-100" aria-hidden />{T("領収書の画像・通帳の明細と結び付いていない金額を含む月")}
        </p>
        <p className="text-[10px] text-slate-400">{T(data.note)}</p>
      </Card>

      <div className="grid gap-3 lg:grid-cols-3">
        <Card title="確認が必要な点" en="Needs Review" className="lg:col-span-2">
          <ul className="divide-y divide-slate-100 text-xs">
            <Check label="証憑のない経費" n={ck.no_evidence.count} amount={ck.no_evidence.amount} href="/expenses/" />
            <Check label="帳簿に入れていない入金（売上の記帳もれの可能性）" n={ck.bank_in.count} amount={ck.bank_in.amount} href="/passbook/" />
            <Check label="帳簿に入れていない出金（経費の記帳もれの可能性）" n={ck.bank_out.count} amount={ck.bank_out.amount} href="/passbook/" />
            <Check label="重複の可能性がある記録" n={ck.duplicates.count} href="/expenses/" />
          </ul>
          {ck.duplicates.rows.length > 0 && (
            <ul className="space-y-1 text-[11px] text-slate-500">
              {ck.duplicates.rows.slice(0, 10).map((d) => (
                <li key={`${d.ids[0]}`} className="font-mono tabular">{d.date.replaceAll("-", "/")} {d.store} {yen(d.amount)} × {d.count}</li>
              ))}
            </ul>
          )}
          {ck.empty_months.length > 0 && <p className="text-[11px] text-amber-700">{T("記録がない月")}: {ck.empty_months.map((m) => m.replace("-", "/")).join("、")}</p>}
        </Card>

        <Card title="領収書画像の一括保存" en="Receipt Images">
          <p className="text-[11px] leading-relaxed text-slate-500">{T("1か月分の領収書画像を、日付のフォルダーに分けて ZIP で保存します。ファイル名は「日付 金額-科目-取引先」です。")}</p>
          <div className="flex items-center gap-2">
            <select id="pl-zip-month" aria-label={T("対象の月")} value={zipMonth} onChange={(e) => setZipMonth(e.target.value)} className={selectCls}>
              {data.months.map((m) => <option key={m} value={m}>{m.replace("-", "/")}</option>)}
            </select>
            <Btn onClick={zip} disabled={!!busy || !zipMonth} className="shrink-0"><FileArchive size={13} />{T(busy === "zip" ? "作成中…" : "ZIP 保存")}</Btn>
          </div>
        </Card>
      </div>
    </div>
  );
}

const ratio = (v: number, base: number) => (base ? `${((v / base) * 100).toFixed(1)}%` : "—");
const num = (v: number) => (v ? (v < 0 ? "−" : "") + Math.abs(v).toLocaleString("ja-JP") : "–");

function Section({ label, lines, base }: { label?: string; lines: ApiMonthlyLine[]; base: number }) {
  return (
    <>
      {label && <tr><th colSpan={15} scope="rowgroup" className="px-4 pb-1 pt-3 text-left text-[10px] font-bold text-slate-400">{T(label)}</th></tr>}
      {lines.map((l) => (
        <tr key={l.label} className="border-b border-slate-50">
          <th scope="row" className="sticky left-0 z-10 max-w-[200px] truncate bg-white px-4 py-1.5 text-left font-normal text-slate-700" title={l.label}>
            {l.label}{l.business_pct !== undefined && l.business_pct !== 100 && <span className="ml-1 text-[10px] text-slate-400">{l.business_pct}%</span>}
          </th>
          {l.amounts.map((v, i) => (
            <td key={i} className={cx("px-1.5 py-1.5 text-right font-mono tabular", l.no_evidence[i] ? "bg-amber-100 text-amber-900" : "text-slate-600")}>{num(v)}</td>
          ))}
          <td className="px-2 py-1.5 text-right font-mono font-semibold text-navy tabular">{num(l.total)}</td>
          <td className="px-4 py-1.5 text-right font-mono text-slate-400 tabular">{ratio(l.total, base)}</td>
        </tr>
      ))}
    </>
  );
}

function Total({ label, v, base }: { label: string; v: { amounts: number[]; total: number }; base: number }) {
  return (
    <tr className="border-y border-slate-200 bg-slate-50 font-bold text-navy">
      <th scope="row" className="sticky left-0 z-10 whitespace-nowrap bg-slate-50 px-4 py-1.5 text-left">{T(label)}</th>
      {v.amounts.map((x, i) => <td key={i} className={cx("px-1.5 py-1.5 text-right font-mono tabular", x < 0 && "text-rose-600")}>{num(x)}</td>)}
      <td className={cx("px-2 py-1.5 text-right font-mono tabular", v.total < 0 && "text-rose-600")}>{num(v.total)}</td>
      <td className="px-4 py-1.5 text-right font-mono tabular">{ratio(v.total, base)}</td>
    </tr>
  );
}

function Check({ label, n, amount, href }: { label: string; n: number; amount?: number; href: string }) {
  return (
    <li className="flex flex-wrap items-center gap-2 py-2">
      <span className={cx("h-2 w-2 shrink-0 rounded-full", n ? "bg-amber-400" : "bg-mint")} aria-hidden />
      <span className="min-w-0 flex-1 text-slate-700">{T(label)}</span>
      <span className="font-mono tabular text-slate-500">{T("{a} 件", { a: n })}{amount !== undefined && n > 0 ? ` · ${yen(amount)}` : ""}</span>
      {n > 0 && <a href={href} className="font-bold text-navy hover:underline">{T("確認する")}</a>}
    </li>
  );
}
