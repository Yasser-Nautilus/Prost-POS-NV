/**
 * SettingsView — admin-only application settings (batch 7, item 4).
 * Currently: number of dine-in tables. The backend validates every order's
 * table number against this value and the table picker reads it too, so the
 * UI and the backend can never disagree again.
 */
import { useEffect, useState } from "react";
import { Settings, Save, Loader2 } from "lucide-react";
import { bridge } from "../bridge";

export function SettingsView() {
  const [tableCount, setTableCount] = useState<number>(12);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    bridge
      .call<{ table_count: number }>("get_app_settings")
      .then((r) => { if (r?.table_count > 0) setTableCount(r.table_count); })
      .catch((e: any) => setMsg({ ok: false, text: e?.message || "تعذر تحميل الإعدادات" }))
      .finally(() => setLoading(false));
  }, []);

  const save = async () => {
    setSaving(true);
    setMsg(null);
    try {
      const r = await bridge.call<{ table_count: number }>("set_app_settings", { table_count: tableCount });
      if (r?.table_count) setTableCount(r.table_count);
      setMsg({ ok: true, text: "تم حفظ الإعدادات" });
    } catch (e: any) {
      setMsg({ ok: false, text: e?.message || "تعذر حفظ الإعدادات" });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="p-6 max-w-xl mx-auto" dir="rtl">
      <h1 className="text-2xl font-extrabold flex items-center gap-2 mb-6">
        <Settings size={26} /> الإعدادات
      </h1>
      {loading ? (
        <Loader2 className="animate-spin" />
      ) : (
        <form
          onSubmit={(e) => { e.preventDefault(); void save(); }}
          className="bg-brand-surface border border-brand-border/60 rounded-2xl p-5 space-y-4"
        >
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
    </div>
  );
}
