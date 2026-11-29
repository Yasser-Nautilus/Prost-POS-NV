/**
 * ConvertOrderDialog — batch 7 (item 8): change an open order to any other type.
 * Collects the data the new type needs; the backend re-validates everything and
 * takes the delivery fee from the chosen zone (never from the client).
 */
import { useEffect, useState } from "react";
import { bridge } from "../bridge";

const TYPES: { id: string; label: string }[] = [
  { id: "dine_in", label: "صالة" },
  { id: "takeaway", label: "تيك أواي" },
  { id: "delivery", label: "دليفري" },
  { id: "pickup", label: "استلام محل" },
];

export function ConvertOrderDialog({ order, onClose, onDone }: { order: any; onClose: () => void; onDone: () => void }) {
  const options = TYPES.filter((t) => t.id !== order.order_type);
  const [newType, setNewType] = useState(options[0].id);
  const [tableNo, setTableNo] = useState("");
  const [phone, setPhone] = useState(order.customer_phone || "");
  const [name, setName] = useState(order.customer_name || "");
  const [address, setAddress] = useState(order.customer_address || "");
  const [zoneId, setZoneId] = useState("");
  const [zones, setZones] = useState<any[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    bridge.call("get_active_zones").then((z: any) => setZones(z || [])).catch(() => {});
  }, []);

  const submit = async () => {
    setBusy(true);
    setError("");
    try {
      await bridge.call("convert_order_type", {
        order_id: order.id,
        new_type: newType,
        table_no: newType === "dine_in" ? parseInt(tableNo) || null : null,
        customer_phone: phone,
        customer_name: name,
        customer_address: address,
        zone_id: newType === "delivery" ? parseInt(zoneId) || null : null,
      });
      onDone();
    } catch (e: any) {
      setError(e?.message || "تعذر تحويل الطلب");
    } finally {
      setBusy(false);
    }
  };

  const field = "w-full min-h-11 rounded-xl bg-brand-dark border border-brand-border px-3 text-white";
  return (
    <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4" dir="rtl">
      <form
        onSubmit={(e) => { e.preventDefault(); void submit(); }}
        className="w-full max-w-md bg-brand-surface border border-brand-border rounded-2xl p-5 space-y-3"
      >
        <h3 className="text-lg font-black text-white">تحويل نوع الطلب #{order.invoice_no || order.id}</h3>
        <div className="flex flex-wrap gap-2">
          {options.map((t) => (
            <button
              type="button"
              key={t.id}
              onClick={(e) => { setNewType(t.id); e.currentTarget.blur(); }}
              className={`min-h-11 px-4 rounded-xl font-bold border ${newType === t.id ? "bg-brand-red text-white border-brand-red" : "text-gray-300 border-brand-border"}`}
            >
              {t.label}
            </button>
          ))}
        </div>
        {newType === "dine_in" && (
          <input autoFocus type="number" min={1} placeholder="رقم الطاولة" value={tableNo} onChange={(e) => setTableNo(e.target.value)} className={field} />
        )}
        {(newType === "delivery" || newType === "pickup") && (
          <>
            <input autoFocus placeholder="رقم الهاتف" value={phone} onChange={(e) => setPhone(e.target.value)} className={field} />
            <input placeholder="اسم العميل (اختياري)" value={name} onChange={(e) => setName(e.target.value)} className={field} />
          </>
        )}
        {newType === "delivery" && (
          <>
            <input placeholder="العنوان" value={address} onChange={(e) => setAddress(e.target.value)} className={field} />
            <select value={zoneId} onChange={(e) => setZoneId(e.target.value)} className={field}>
              <option value="">-- اختر المنطقة --</option>
              {zones.map((z) => (
                <option key={z.id} value={z.id}>{z.name} ({Number(z.delivery_fee || 0).toFixed(0)} ج.م)</option>
              ))}
            </select>
          </>
        )}
        {error && <p className="text-red-400 text-sm" role="alert">{error}</p>}
        <div className="flex gap-2 pt-1">
          <button type="submit" data-enter-primary disabled={busy} className="flex-1 min-h-12 rounded-xl bg-brand-red text-white font-black disabled:opacity-50">
            تحويل
          </button>
          <button type="button" onClick={onClose} className="min-h-12 px-5 rounded-xl border border-brand-border text-gray-300 font-bold">
            إلغاء
          </button>
        </div>
      </form>
    </div>
  );
}

export function ConvertButton({ order }: { order: any }) {
  if (["completed", "cancelled", "out_for_delivery", "delivered"].includes(order.status) || order.is_paid) return null;
  return (
    <button
      onClick={() => window.dispatchEvent(new CustomEvent("convert-order", { detail: order }))}
      className="mx-1.5 py-1 px-2 bg-brand-card/60 text-gray-200 border border-brand-border/40 hover:bg-brand-card rounded-lg text-[10px] font-bold transition-all"
      title="تحويل نوع الطلب"
    >
      تحويل
    </button>
  );
}
