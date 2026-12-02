/**
 * SettingsView — admin-only application settings (batch 7, item 4).
 * Currently: number of dine-in tables. The backend validates every order's
 * table number against this value and the table picker reads it too, so the
 * UI and the backend can never disagree again.
 */
import { useEffect, useRef, useState } from "react";
import { Settings, Save, Loader2, RefreshCw, Printer } from "lucide-react";
import { bridge } from "../bridge";

interface UpdateStep { name: string; status: string; detail?: string }
interface UpdateStatus { state: string; steps: UpdateStep[]; needs_restart: boolean; error: string | null }

export function SettingsView() {
  // Batch 8 (item 6): one-click system update (git pull + frontend build).
  const [update, setUpdate] = useState<UpdateStatus | null>(null);
  const [confirmUpdate, setConfirmUpdate] = useState(false);
  const [updateErr, setUpdateErr] = useState("");
  const pollRef = useRef<number | null>(null);

  const stopPoll = () => { if (pollRef.current !== null) { window.clearInterval(pollRef.current); pollRef.current = null; } };
  useEffect(() => stopPoll, []);

  const pollUpdate = () => {
    stopPoll();
    pollRef.current = window.setInterval(async () => {
      try {
        const st = await bridge.call<UpdateStatus>("get_system_update_status");
        setUpdate(st);
        if (st.state !== "running") stopPoll();
        if (st.state === "done" && st.needs_restart) {
          // Batch 12: relaunch by itself after a finished update.
          setTimeout(() => {
            bridge.call("restart_app").catch((e: any) =>
              setUpdateErr(e?.message || "تعذر إعادة التشغيل. اقفل البرنامج وافتحه يدويًا"));
          }, 2000);
        }
      } catch (e: any) {
        setUpdateErr(e?.message || "تعذر قراءة حالة التحديث");
        stopPoll();
      }
    }, 1500);
  };

  const startUpdate = async () => {
    setConfirmUpdate(false);
    setUpdateErr("");
    try {
      const st = await bridge.call<UpdateStatus>("start_system_update");
      setUpdate(st);
      pollUpdate();
    } catch (e: any) {
      setUpdateErr(e?.message || "تعذر بدء التحديث");
    }
  };

  // Batch 15: printer status (connected or not) with a re-check button.
  const PRINTER_LABELS: Record<string, string> = { kitchen: "طابعة المطبخ", cashier_1: "طابعة الكاشير 1", cashier_2: "طابعة الكاشير 2" };
  const [printers, setPrinters] = useState<Record<string, boolean> | null>(null);
  const [printerBusy, setPrinterBusy] = useState(false);
  const [printerErr, setPrinterErr] = useState("");
  const loadPrinters = async (refresh = false) => {
    setPrinterBusy(true); setPrinterErr("");
    try {
      setPrinters(await bridge.call<Record<string, boolean>>("get_printer_status", refresh ? { refresh: true } : {}));
    } catch (e: any) {
      setPrinterErr(e?.message || "تعذر قراءة حالة الطابعات");
    } finally {
      setPrinterBusy(false);
    }
  };
  useEffect(() => { void loadPrinters(); }, []);

  // Batch 9 (item 9): owner Telegram bot. Token is write-only.
  const [tgTokenSet, setTgTokenSet] = useState(false);
  const [tgToken, setTgToken] = useState("");
  const [tgIds, setTgIds] = useState("");
  const [tgDisc, setTgDisc] = useState("");
  const [tgExp, setTgExp] = useState("");
  const [tgMsg, setTgMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const loadTg = () =>
    bridge
      .call<{ token_set: boolean; allowed_ids: string; alert_discount: number; alert_expense: number }>("get_telegram_settings")
      .then((r) => {
        setTgTokenSet(!!r?.token_set); setTgIds(r?.allowed_ids || "");
        setTgDisc(r?.alert_discount ? String(r.alert_discount) : ""); setTgExp(r?.alert_expense ? String(r.alert_expense) : "");
      })
      .catch((e: any) => setTgMsg({ ok: false, text: e?.message || "تعذر تحميل إعدادات البوت" }));
  useEffect(() => { void loadTg(); }, []);
  const saveTg = async (clearToken = false) => {
    setTgMsg(null);
    try {
      const r = await bridge.call<{ token_set: boolean; allowed_ids: string; alert_discount: number; alert_expense: number }>("set_telegram_settings", {
        allowed_ids: tgIds,
        alert_discount: tgDisc,
        alert_expense: tgExp,
        ...(clearToken ? { clear_token: true } : tgToken.trim() ? { token: tgToken.trim() } : {}),
      });
      setTgTokenSet(!!r?.token_set);
      setTgIds(r?.allowed_ids || "");
      setTgDisc(r?.alert_discount ? String(r.alert_discount) : ""); setTgExp(r?.alert_expense ? String(r.alert_expense) : "");
      setTgToken("");
      setTgMsg({ ok: true, text: "تم حفظ إعدادات البوت" });
    } catch (e: any) {
      setTgMsg({ ok: false, text: e?.message || "تعذر حفظ إعدادات البوت" });
    }
  };

  // Batch 12: re-send a closed day to the Google Sheet.
  interface ClosedDay {
    id: number; date: string; closed_at: string; opened_at?: string | null; tab: string;
    shift_ids?: number[]; owners?: string[];
  }
  const hhmm = (t?: string | null) => (t && t.length >= 16 ? t.slice(11, 16) : "");
  const [days, setDays] = useState<ClosedDay[]>([]);
  const [daysErr, setDaysErr] = useState("");
  const [syncRes, setSyncRes] = useState<Record<number, { status: string; message: string } | "busy">>({});
  useEffect(() => {
    bridge.call<ClosedDay[]>("get_closed_days").then((r) => setDays(r || []))
      .catch((e: any) => setDaysErr(e?.message || "تعذر تحميل الأيام المقفولة"));
  }, []);
  // Upload sheets.json (month -> spreadsheet id). New months are merged in; no file copying by hand.
  interface SheetsStatus { configured: string[]; missing: string[]; through: string; added?: string[]; changed?: string[] }
  const [sheetsCfg, setSheetsCfg] = useState<SheetsStatus | null>(null);
  const [sheetsMsg, setSheetsMsg] = useState<{ ok: boolean; text: string } | null>(null);
  useEffect(() => {
    bridge.call<SheetsStatus>("get_sheets_config").then((r) => setSheetsCfg(r)).catch(() => undefined);
  }, []);
  const uploadSheets = async (file: File | undefined) => {
    if (!file) return;
    setSheetsMsg(null);
    try {
      const content = await file.text();
      const r = await bridge.call<SheetsStatus>("save_sheets_config", { content });
      setSheetsCfg(r);
      setSheetsMsg({ ok: true, text: `تم الحفظ: ${r.added?.length || 0} شهر جديد، ${r.changed?.length || 0} متغير` });
    } catch (e: any) {
      setSheetsMsg({ ok: false, text: e?.message || "تعذر حفظ الملف" });
    }
  };
  const resync = async (id: number) => {
    setSyncRes((m) => ({ ...m, [id]: "busy" }));
    try {
      const r = await bridge.call<{ status: string; message: string }>("resync_sheet", { day_id: id });
      setSyncRes((m) => ({ ...m, [id]: r }));
    } catch (e: any) {
      setSyncRes((m) => ({ ...m, [id]: { status: "error", message: e?.message || "تعذرت المزامنة" } }));
    }
  };

  const [tableCount, setTableCount] = useState<number>(12);
  // Batch 17 item 4: does this shop have printers at all?
  const [printersEnabled, setPrintersEnabled] = useState<boolean>(true);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    bridge
      .call<{ table_count: number; printers_enabled: boolean }>("get_app_settings")
      .then((r) => {
        if (r?.table_count > 0) setTableCount(r.table_count);
        if (typeof r?.printers_enabled === "boolean") setPrintersEnabled(r.printers_enabled);
      })
      .catch((e: any) => setMsg({ ok: false, text: e?.message || "تعذر تحميل الإعدادات" }))
      .finally(() => setLoading(false));
  }, []);

  const save = async () => {
    setSaving(true);
    setMsg(null);
    try {
      const r = await bridge.call<{ table_count: number; printers_enabled: boolean }>(
        "set_app_settings",
        { table_count: tableCount, printers_enabled: printersEnabled },
      );
      if (r?.table_count) setTableCount(r.table_count);
      if (typeof r?.printers_enabled === "boolean") setPrintersEnabled(r.printers_enabled);
      setMsg({ ok: true, text: "تم حفظ الإعدادات" });
    } catch (e: any) {
      setMsg({ ok: false, text: e?.message || "تعذر حفظ الإعدادات" });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="h-full overflow-y-auto" dir="rtl" data-testid="settings-scroll">
    <div className="p-6 pb-16 max-w-6xl mx-auto">
      <h1 className="text-2xl font-extrabold flex items-center gap-2 mb-6">
        <Settings size={26} /> الإعدادات
      </h1>
      <div className="grid gap-6 lg:grid-cols-2 items-start" data-testid="settings-grid">
      <div className="flex flex-col gap-6">
      {loading ? (
        <Loader2 className="animate-spin" />
      ) : (
        <form
          onSubmit={(e) => { e.preventDefault(); void save(); }}
          className="bg-brand-surface border border-brand-border/60 rounded-2xl p-5 space-y-4"
          aria-label="الصالة"
        >
          <h2 className="font-bold text-lg">الصالة</h2>
          <label className="block">
            <span className="block font-bold mb-2">عدد الطاولات في الصالة</span>
            <input
              type="number"
              min={1}
              max={99}
              value={tableCount}
              onChange={(e) => setTableCount(Math.max(1, Math.min(99, Number(e.target.value) || 1)))}
              className="w-32 min-h-12 rounded-xl bg-brand-dark border border-brand-border px-3 text-lg font-bold"
            />
            <span className="block text-sm text-gray-400 mt-2">
              يظهر في شاشة اختيار الطاولة ويُطبَّق على كل الطلبات (من 1 إلى 99).
            </span>
          </label>
          <label className="flex items-start gap-3 rounded-xl border border-brand-border/60 p-3 cursor-pointer">
            <input
              type="checkbox"
              checked={printersEnabled}
              onChange={(e) => setPrintersEnabled(e.target.checked)}
              className="h-5 w-5 mt-0.5 accent-brand-red shrink-0"
            />
            <span>
              <span className="block font-bold">الطابعات موجودة على الجهاز</span>
              <span className="block text-sm text-gray-400 mt-1">
                لو الفروع أو الجهاز من غير طابعات، شيل العلامة: البرنامج يشتغل عادي — أوردرات، قفل يوم، وتسوية سواقين — من غير أي رسالة خطأ طباعة.
              </span>
            </span>
          </label>
          <button
            type="submit"
            disabled={saving}
            className="min-h-12 px-5 rounded-xl bg-brand-red text-white font-bold flex items-center gap-2 disabled:opacity-50"
          >
            {saving ? <Loader2 size={18} className="animate-spin" /> : <Save size={18} />} حفظ
          </button>
          {msg && <p className={msg.ok ? "text-green-400" : "text-red-400"}>{msg.text}</p>}
        </form>
      )}

      <div className="bg-brand-surface border border-brand-border/60 rounded-2xl p-5 space-y-3" aria-label="الشيت">
        <h2 className="font-bold text-lg flex items-center gap-2"><RefreshCw size={20} /> مزامنة الشيت</h2>
        <p className="text-sm text-gray-400">
          الشيت بيتحدث لوحده وقت قفل اليوم ومن غير إعادة محاولة. لو فشل أو اتغير الشيت، اختار اليوم وأعد المزامنة (بتكتب في نفس الخانات).
        </p>
        <div className="rounded-xl border border-brand-border/60 p-3 space-y-2" data-testid="sheets-upload">
          <label className="font-bold block">ملف الشيتات (sheets.json)</label>
          <input
            type="file"
            accept=".json,application/json"
            aria-label="رفع ملف الشيتات"
            onChange={(e) => { void uploadSheets(e.target.files?.[0]); e.target.value = ""; }}
            className="block w-full text-sm"
          />
          {sheetsCfg && (
            <p className="text-sm text-gray-300">
              مسجل {sheetsCfg.configured.length} شهر.
              {sheetsCfg.missing.length > 0
                ? ` ناقص ${sheetsCfg.missing.length} شهر لحد ${sheetsCfg.through}، أولهم ${sheetsCfg.missing[0]}.`
                : ` كل الشهور مغطاة لحد ${sheetsCfg.through}.`}
            </p>
          )}
          {sheetsMsg && <p className={`text-sm font-bold ${sheetsMsg.ok ? "text-green-400" : "text-red-400"}`} role="status">{sheetsMsg.text}</p>}
        </div>
        {daysErr && <p className="text-red-400" role="alert">{daysErr}</p>}
        {days.length === 0 && !daysErr && <p className="text-sm text-gray-400">مفيش أيام مقفولة لسه.</p>}
        <ul className="space-y-2">
          {days.map((d) => {
            const r = syncRes[d.id];
            return (
              <li key={d.id} className="rounded-xl border border-brand-border/60 p-3" data-testid={`closed-day-${d.id}`}>
                <div className="flex items-center justify-between gap-2">
                  <span className="font-bold">
                    {d.date} <span className="text-sm text-gray-400" dir="ltr">({d.tab})</span>
                    <span className="block text-sm font-normal text-gray-300">
                      {(d.shift_ids?.length || 0) > 1 ? "ورديات" : "وردية"} {(d.shift_ids || [d.id]).map((n) => `#${n}`).join("، ")}
                      {d.owners && d.owners.length > 0 && ` · ${d.owners.join("، ")}`}
                      {hhmm(d.opened_at) && ` · فتح ${hhmm(d.opened_at)}`}
                      {hhmm(d.closed_at) && ` · قفل ${hhmm(d.closed_at)}`}
                    </span>
                  </span>
                  <button
                    type="button"
                    disabled={r === "busy"}
                    onClick={() => void resync(d.id)}
                    className="min-h-12 px-4 rounded-xl bg-brand-red text-white font-bold flex items-center gap-2 disabled:opacity-50"
                  >
                    {r === "busy" ? <Loader2 size={18} className="animate-spin" /> : <RefreshCw size={18} />} إعادة مزامنة الشيت
                  </button>
                </div>
                {r && r !== "busy" && (
                  <p className={`mt-2 text-sm font-bold ${r.status === "ok" ? "text-green-400" : r.status === "skipped" ? "text-yellow-400" : "text-red-400"}`} role="status">{r.message}</p>
                )}
              </li>
            );
          })}
        </ul>
      </div>
      </div>

      <div className="flex flex-col gap-6">
      <form
        onSubmit={(e) => { e.preventDefault(); void saveTg(); }}
        className="bg-brand-surface border border-brand-border/60 rounded-2xl p-5 space-y-3"
        aria-label="بوت تيليجرام للمالك"
      >
        <h2 className="font-bold text-lg">بوت تيليجرام للمالك</h2>
        <p className="text-sm text-gray-400">
          بيعرض للمالك بس (بأزرار): الكاشير الحالي، المبيعات، المصروفات، الوردية، السواقين، الأكتر مبيعا، المعلق، والأيام الفاتتة، ويبعت تنبيهات وملخص قفل الوردية. قراءة فقط، والتغيير هنا بيشتغل من غير ريستارت.
        </p>
        <label className="block">
          <span className="block font-bold mb-1">توكن البوت {tgTokenSet && <span className="text-green-400 text-sm">(محفوظ)</span>}</span>
          <input
            type="password"
            autoComplete="off"
            dir="ltr"
            value={tgToken}
            onChange={(e) => setTgToken(e.target.value)}
            placeholder={tgTokenSet ? "اكتب توكن جديد للتغيير" : "الصق التوكن من BotFather"}
            className="w-full min-h-12 rounded-xl bg-brand-dark border border-brand-border px-3 font-mono"
          />
        </label>
        <label className="block">
          <span className="block font-bold mb-1">أرقام تيليجرام المسموح لها</span>
          <input
            type="text"
            dir="ltr"
            value={tgIds}
            onChange={(e) => setTgIds(e.target.value)}
            placeholder="123456789, 987654321"
            className="w-full min-h-12 rounded-xl bg-brand-dark border border-brand-border px-3 font-mono"
          />
          <span className="block text-sm text-gray-400 mt-1">أي رقم غير مكتوب هنا بيتجاهله البوت. افصل بين الأرقام بفاصلة.</span>
        </label>
        <div className="grid grid-cols-2 gap-3">
          <label className="block">
            <span className="block font-bold mb-1">تنبيه خصم أكبر من (ج.م)</span>
            <input
              type="number" min={0} step="any" inputMode="decimal" dir="ltr"
              value={tgDisc} onChange={(e) => setTgDisc(e.target.value)} placeholder="مقفل"
              aria-label="حد تنبيه الخصم"
              className="w-full min-h-12 rounded-xl bg-brand-dark border border-brand-border px-3 font-mono"
            />
          </label>
          <label className="block">
            <span className="block font-bold mb-1">تنبيه مصروف أكبر من (ج.م)</span>
            <input
              type="number" min={0} step="any" inputMode="decimal" dir="ltr"
              value={tgExp} onChange={(e) => setTgExp(e.target.value)} placeholder="مقفل"
              aria-label="حد تنبيه المصروف"
              className="w-full min-h-12 rounded-xl bg-brand-dark border border-brand-border px-3 font-mono"
            />
          </label>
        </div>
        <span className="block text-sm text-gray-400">سيب الخانة فاضية أو 0 لإيقاف التنبيه. تنبيه إلغاء الأوردر وملخص قفل الوردية شغالين دايما.</span>
        <div className="flex items-center gap-2">
          <button type="submit" className="min-h-12 px-5 rounded-xl bg-brand-red text-white font-bold flex items-center gap-2">
            <Save size={18} /> حفظ البوت
          </button>
          {tgTokenSet && (
            <button type="button" onClick={() => void saveTg(true)} className="min-h-12 px-5 rounded-xl border border-brand-border font-bold">
              مسح التوكن
            </button>
          )}
        </div>
        {tgMsg && <p className={tgMsg.ok ? "text-green-400" : "text-red-400"} role="status">{tgMsg.text}</p>}
      </form>

      <div className="bg-brand-surface border border-brand-border/60 rounded-2xl p-5 space-y-3">
        <h2 className="font-bold text-lg flex items-center gap-2"><Printer size={20} /> الطابعات</h2>
        {printers && Object.keys(printers).length === 0 && <p className="text-gray-400">مفيش طابعات متظبطة.</p>}
        {printers && (
          <ul className="space-y-1" aria-label="حالة الطابعات">
            {Object.entries(printers).map(([key, ok]) => (
              <li key={key} className={ok ? "text-green-400" : "text-red-400"}>
                {ok ? "✓" : "✗"} {PRINTER_LABELS[key] || key}: {ok ? "متصلة" : "مش متصلة"}
              </li>
            ))}
          </ul>
        )}
        {printerErr && <p className="text-red-400" role="alert">{printerErr}</p>}
        <button
          type="button" disabled={printerBusy} onClick={() => void loadPrinters(true)}
          className="min-h-12 px-5 rounded-xl border border-brand-border font-bold flex items-center gap-2 disabled:opacity-50"
        >
          {printerBusy ? <Loader2 size={18} className="animate-spin" /> : <RefreshCw size={18} />} افحص الطابعات
        </button>
      </div>

      <div className="bg-brand-surface border border-brand-border/60 rounded-2xl p-5 space-y-3">
        <h2 className="font-bold text-lg flex items-center gap-2"><RefreshCw size={20} /> تحديث النظام</h2>
        <p className="text-sm text-gray-400">
          بياخد نسخة احتياطية من الداتا بيز، يسحب آخر تحديث، ويبني الواجهة. بعدها البرنامج بيقفل ويفتح لوحده.
        </p>
        {!confirmUpdate ? (
          <button
            type="button"
            disabled={update?.state === "running"}
            onClick={() => setConfirmUpdate(true)}
            className="min-h-12 px-5 rounded-xl bg-brand-red text-white font-bold flex items-center gap-2 disabled:opacity-50"
          >
            {update?.state === "running" ? <Loader2 size={18} className="animate-spin" /> : <RefreshCw size={18} />} تحديث النظام
          </button>
        ) : (
          <div className="flex items-center gap-2" role="alertdialog" aria-label="تأكيد التحديث">
            <span className="font-bold">متأكد إنك عايز تحدّث دلوقتي؟ اتأكد إن مفيش أوردرات شغالة.</span>
            <button type="button" data-enter-primary onClick={() => void startUpdate()} className="min-h-12 px-5 rounded-xl bg-brand-red text-white font-bold">تأكيد</button>
            <button type="button" onClick={() => setConfirmUpdate(false)} className="min-h-12 px-5 rounded-xl border border-brand-border font-bold">إلغاء</button>
          </div>
        )}
        {updateErr && <p className="text-red-400" role="alert">{updateErr}</p>}
        {update && update.steps.length > 0 && (
          <ul className="space-y-1 text-sm" aria-label="خطوات التحديث">
            {update.steps.map((st) => (
              <li key={st.name} className={st.status === "error" ? "text-red-400" : st.status === "ok" ? "text-green-400" : "text-gray-300"}>
                {st.status === "ok" ? "✓" : st.status === "error" ? "✗" : "…"} {st.name}
                {st.detail && <pre className="whitespace-pre-wrap text-xs text-gray-400 mt-1" dir="ltr">{st.detail}</pre>}
              </li>
            ))}
          </ul>
        )}
        {update?.state === "error" && <p className="text-red-400 font-bold" role="alert">فشل التحديث: {update.error}</p>}
        {update?.needs_restart && (
          <p className="text-green-400 font-bold" role="status">تم التحديث. البرنامج هيقفل ويفتح لوحده خلال ثواني.</p>
        )}
      </div>
      </div>
      </div>
    </div>
    </div>
  );
}
