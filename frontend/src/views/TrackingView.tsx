import { ManagerApprovalDialog } from "../components/ManagerApprovalDialog";
import React, { useState, useEffect, useCallback } from "react";
import {
  Eye, RefreshCw, Loader2, X, Printer, RotateCcw,
  UtensilsCrossed, Truck, Package, ShoppingBag, History, Archive, Clock, HandCoins
} from "lucide-react";

// Takeaway stays on the live board this long after payment, then auto-archives.
// Keep in sync with OrderService.TAKEAWAY_AUTO_CLOSE_MINUTES on the backend.
const TAKEAWAY_WINDOW_SECS = 30 * 60;
import { bridge } from "../bridge";
import { ConvertOrderDialog, ConvertButton } from "../components/ConvertOrderDialog";
import { CustomerHistoryModal } from "../components/CustomerHistoryModal";

interface TrackingViewProps {
  currentUser: any;
  onResumeOrder?: (order: any) => void;
  // CHANGED: hand a pickup order to POS for payment on handover ("تسليم").
  onHandoverOrder?: (order: any) => void;
}

const ORDER_TYPE_LABELS: Record<string, { label: string; icon: any; color: string }> = {
  dine_in:  { label: "صالة",        icon: UtensilsCrossed, color: "text-brand-red bg-brand-red/10 border-brand-red/30" },
  takeaway: { label: "تيك أواي",     icon: ShoppingBag,    color: "text-brand-teal bg-brand-teal/10 border-brand-teal/30" },
  delivery: { label: "دليفري",       icon: Truck,           color: "text-blue-400 bg-blue-900/20 border-blue-800/30" },
  pickup:   { label: "استلام محل",   icon: Package,         color: "text-purple-400 bg-purple-900/20 border-purple-800/30" },
};

const STATUS_LABELS: Record<string, { label: string; color: string }> = {
  new:              { label: "جديد — في الانتظار",  color: "text-yellow-400" },
  confirmed:        { label: "مؤكد",                 color: "text-brand-red" },
  out_for_delivery: { label: "خرج للتوصيل",          color: "text-blue-400" },
  completed:        { label: "مكتمل",                 color: "text-green-400" },
  cancelled:        { label: "ملغي",                  color: "text-red-400" },
};

// Batch 7 (items 2/9): an order is "late" when it has been waiting this long
// without leaving with a driver.
const LATE_ORDER_SECS = 45 * 60;

/** Seconds since an order was created. The backend measures it with the same
 *  clock that stamped created_at (`elapsed_seconds`), so the browser's time
 *  zone can never shift it (the old "02:00:11" on a brand-new order). Once a
 *  delivery order has left with a driver, the timer stops at the time it took
 *  to dispatch (`seconds_to_dispatch`). */
function orderElapsedSecs(order: any, nowMs: number): number | null {
  if (order?.seconds_to_dispatch != null && order?.status === "out_for_delivery") {
    return order.seconds_to_dispatch;
  }
  if (order?.elapsed_seconds != null) {
    const base = order._fetched_at ?? nowMs;
    return Math.max(0, order.elapsed_seconds + Math.floor((nowMs - base) / 1000));
  }
  if (!order?.created_at) return null;
  return Math.max(0, Math.floor((nowMs - new Date(String(order.created_at).replace(" ", "T")).getTime()) / 1000));
}

/** A delivery order stuck for 45+ minutes without leaving with a driver. */
function isLateOrder(order: any, nowMs: number): boolean {
  if (order?.order_type !== "delivery" || order?.status === "out_for_delivery") return false;
  const secs = orderElapsedSecs(order, nowMs);
  return secs != null && secs >= LATE_ORDER_SECS;
}

function formatSecs(secs: number | null): string {
  if (secs == null) return "—";
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  return [h, m, s].map((v) => v.toString().padStart(2, "0")).join(":");
}

/** One shared 1-second clock for a table, so every row (and its late colour) updates together. */
function useNowMs(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  return now;
}

/** Self-updating timer cell */
const LiveTimer: React.FC<{ order: any; nowMs: number; urgentSecs?: number }> = ({ order, nowMs, urgentSecs = 1800 }) => {
  const secs = orderElapsedSecs(order, nowMs);
  const stopped = order?.status === "out_for_delivery" && order?.seconds_to_dispatch != null;
  const isUrgent = !stopped && secs != null && secs >= urgentSecs;
  return (
    <span className={`font-mono font-bold tabular-nums text-xs ${stopped ? "text-gray-400" : isUrgent ? "text-red-400 animate-pulse" : "text-brand-red"}`}>
      {formatSecs(secs)}
    </span>
  );
};

/** Countdown to a deadline `windowSecs` after `since` → "MM:SS" remaining. */
const CountdownTimer: React.FC<{ since: string | null; windowSecs: number }> = ({ since, windowSecs }) => {
  // bearbeitet: remaining als useCallback, damit es als effect-dep genutzt werden kann (lint fix)
  const remaining = useCallback(() => {
    if (!since) return windowSecs;
    const elapsed = Math.floor((Date.now() - new Date(since).getTime()) / 1000);
    return windowSecs - elapsed;
  }, [since, windowSecs]);
  const [left, setLeft] = useState(remaining);
  useEffect(() => {
    const id = setInterval(() => setLeft(remaining()), 1000);
    return () => clearInterval(id);
  }, [remaining]);

  if (left <= 0) {
    return <span className="font-bold text-[10px] text-gray-500">انتهى — يُؤرشَف</span>;
  }
  const m = Math.floor(left / 60);
  const s = left % 60;
  const urgent = left <= 300; // last 5 minutes
  return (
    <span className={`inline-flex items-center gap-1 font-mono font-bold tabular-nums text-xs ${urgent ? "text-red-400 animate-pulse" : "text-brand-teal"}`}>
      <Clock size={11} />
      {/* bearbeitet: Minuten auf 2 Stellen auffüllen → 04:05 statt 4:05 */}
      {m.toString().padStart(2, "0")}:{s.toString().padStart(2, "0")}
    </span>
  );
};

const ReprintButton: React.FC<{ order: any; onReprint: (id: number) => void; printingId: number | null }> = ({ order, onReprint, printingId }) => (
  <button type="button" disabled={printingId !== null}
    onClick={(e) => { e.stopPropagation(); onReprint(order.id); }}
    aria-label={`إعادة طباعة الفاتورة ${order.invoice_no || order.id}`}
    title="إعادة طباعة نسخة" className="inline-flex items-center gap-1 py-1.5 px-2 rounded-lg border border-brand-border/50 text-gray-300 hover:text-white hover:bg-brand-card disabled:opacity-40 text-xs">
    {printingId === order.id ? <Loader2 size={13} className="animate-spin" /> : <Printer size={13} />} نسخة
  </button>
);

// Resends a saved order to the kitchen printer (marked REPRINT on the ticket),
// e.g. after the kitchen ticket failed at confirm time.
const KitchenReprintButton: React.FC<{ order: any }> = ({ order }) => {
  const [busy, setBusy] = useState(false);
  if (order.status === "cancelled") return null;
  // kitchen_print: "failed" = retries used up, resend by hand; "pending" = queue still retrying.
  const failed = order.kitchen_print === "failed";
  const pending = order.kitchen_print === "pending";
  const send = async () => {
    if (busy) return;
    setBusy(true);
    try {
      await bridge.call("reprint_kitchen_ticket", { order_id: order.id });
      alert("تم إرسال الطلب للمطبخ");
    } catch (e: any) {
      alert(e.message || "تعذرت طباعة تذكرة المطبخ");
    } finally { setBusy(false); }
  };
  return (
    <button type="button" disabled={busy}
      onClick={(e) => { e.stopPropagation(); send(); }}
      aria-label={`إعادة إرسال الطلب ${order.invoice_no || order.id} للمطبخ`}
      title={failed ? "لم تُطبع تذكرة المطبخ — اضغط لإعادة الإرسال" : pending ? "جارٍ إعادة محاولة طباعة تذكرة المطبخ تلقائياً" : "إعادة طباعة تذكرة المطبخ"}
      className={`inline-flex items-center gap-1 py-1.5 px-2 rounded-lg border text-xs disabled:opacity-40 hover:bg-brand-card ${
        failed ? "border-brand-red/60 text-brand-red font-bold" : pending ? "border-amber-400/50 text-amber-300" : "border-brand-border/50 text-gray-300 hover:text-white"}`}>
      {busy || pending ? <Loader2 size={13} className="animate-spin" /> : <Printer size={13} />} {failed ? "مطبخ!" : "مطبخ"}
    </button>
  );
};

// ─── Per-type table columns ───────────────────────────────────────────────────

// Dine-in rows are fully clickable: tapping a table opens it in the POS so the
// cashier can add items, settle & close, or move it to another table. No inline
// action column — the whole row is the affordance.
const DineInTable: React.FC<{ orders: any[]; onResume: (o: any) => void; onCancel: (id: number) => void; onReprint: (id: number) => void; printingId: number | null; canCancel: boolean }> =
  ({ orders, onResume, onCancel, onReprint, printingId, canCancel }) => {
    const nowMs = useNowMs();
    return (
    <table className="w-full text-sm">
      <thead>
        <tr className="bg-brand-card/80 text-gray-400 text-xs">
          <th className="py-2.5 px-3 text-right">#فاتورة</th>
          <th className="py-2.5 px-3 text-right">الطاولة</th>
          <th className="py-2.5 px-3 text-right">العناصر</th>
          <th className="py-2.5 px-3 text-center">الحالة</th>
          <th className="py-2.5 px-3 text-center">المنقضي</th>
          <th className="py-2.5 px-3 text-center font-mono">الإجمالي</th>
          <th className="py-2.5 px-3 text-center">إجراء</th>
        </tr>
      </thead>
      <tbody>
        {orders.map((order, i) => {
          const status = STATUS_LABELS[order.status] || { label: order.status, color: "text-gray-400" };
          return (
            <tr
              key={order.id}
              onClick={() => onResume(order)}
              title="افتح الطاولة"
              className={`border-t border-brand-border/20 cursor-pointer hover:bg-brand-red/5 transition-colors ${i % 2 === 0 ? "bg-brand-dark" : "bg-brand-card/20"}`}
            >
              <td className="py-2.5 px-3 text-gray-400 font-mono text-xs">#{order.invoice_no || order.id}</td>
              <td className="py-2.5 px-3">
                <span className="text-brand-red font-black text-lg font-mono">{order.table_no || "—"}</span>
              </td>
              <td className="py-2.5 px-3 text-gray-400 text-xs">
                {(order.items || []).slice(0, 2).map((it: any, j: number) => (
                  <div key={j}>{it.product_name} ×{it.quantity}</div>
                ))}
                {(order.items || []).length > 2 && <div className="text-gray-600">+{order.items.length - 2} أخرى</div>}
              </td>
              <td className="py-2.5 px-3 text-center">
                <span className={`text-[10px] font-bold ${status.color}`}>{status.label}</span>
              </td>
              <td className="py-2.5 px-3 text-center">
                <LiveTimer order={order} nowMs={nowMs} urgentSecs={1800} />
              </td>
              <td className="py-2.5 px-3 text-center text-brand-red font-black font-mono text-sm">
                {(order.total || 0).toFixed(2)} ج.م
              </td>
              {/* CHANGED: cancel (x) now available on dine-in too. stopPropagation
                  keeps the row's click (open table) from firing. */}
              <td className="py-2.5 px-3 text-center" onClick={(e) => e.stopPropagation()}>
                <ReprintButton order={order} onReprint={onReprint} printingId={printingId} />
                <KitchenReprintButton order={order} />
                <ConvertButton order={order} />
                {canCancel && order.status !== "completed" && order.status !== "cancelled" && (
                  <button
                    onClick={() => onCancel(order.id)}
                    className="py-1 px-2 bg-red-950/20 text-red-400 border border-red-900/30 hover:bg-red-950/40 rounded-lg text-[10px] font-bold transition-all"
                    title="إلغاء الطلب"
                  >
                    <X size={11} />
                  </button>
                )}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
    );
  };

const DeliveryPickupTable: React.FC<{ orders: any[]; onCancel: (id: number) => void; onResume: (o: any) => void; onReprint: (id: number) => void; printingId: number | null; canCancel: boolean; onViewCustomer?: (order: any) => void; onHandover?: (o: any) => void }> =
  ({ orders, onCancel, onResume, onReprint, printingId, canCancel, onViewCustomer, onHandover }) => {
    const nowMs = useNowMs();
    return (
    <table className="w-full text-sm">
      <thead>
        <tr className="bg-brand-card/80 text-gray-400 text-xs">
          <th className="py-2.5 px-3 text-right">#فاتورة</th>
          <th className="py-2.5 px-3 text-right">العميل</th>
          <th className="py-2.5 px-3 text-right w-[40%]">المنطقة/العنوان</th>
          <th className="py-2.5 px-3 text-center">الحالة</th>
          <th className="py-2.5 px-3 text-center">المنقضي</th>
          <th className="py-2.5 px-3 text-center font-mono">الإجمالي</th>
          <th className="py-2.5 px-3 text-center">إجراء</th>
        </tr>
      </thead>
      <tbody>
        {orders.map((order, i) => {
          const status = STATUS_LABELS[order.status] || { label: order.status, color: "text-gray-400" };
          // Items can be added until the order actually leaves: for delivery that
          // is when it goes out with a driver, for pickup when it is completed.
          const canAddItems =
            order.status !== "out_for_delivery" &&
            order.status !== "completed" &&
            order.status !== "cancelled";
          return (
            // CHANGED: whole row is now clickable → opens the order in POS, like dine-in.
            <tr
              key={order.id}
              onClick={() => canAddItems && onResume(order)}
              className={`border-t border-brand-border/20 transition-colors ${canAddItems ? "cursor-pointer hover:bg-brand-red/5" : ""} ${isLateOrder(order, nowMs) ? "bg-red-900/40 border-red-700/50" : i % 2 === 0 ? "bg-brand-dark" : "bg-brand-card/20"}`}
              title={isLateOrder(order, nowMs) ? "متأخر: أكثر من 45 دقيقة ولم يخرج للتوصيل" : canAddItems ? "افتح الطلب" : undefined}
            >
              <td className="py-2.5 px-3 text-gray-400 font-mono text-xs">#{order.invoice_no || order.id}</td>
              <td className="py-2.5 px-3">
                {onViewCustomer && order.customer_id ? (
                  <button
                    onClick={(e) => { e.stopPropagation(); onViewCustomer(order); }}
                    className="text-right group"
                    title="عرض تاريخ العميل"
                  >
                    <span className="text-white font-bold text-sm group-hover:text-brand-red transition-colors flex items-center gap-1">
                      {order.customer_name || "—"}
                      <History size={10} className="opacity-0 group-hover:opacity-100 transition-opacity text-brand-red" />
                    </span>
                    {order.customer_phone && (
                      <span className="text-gray-500 font-mono block text-[10px]">{order.customer_phone}</span>
                    )}
                  </button>
                ) : (
                  <div>
                    <span className="text-white font-bold text-sm">{order.customer_name || "—"}</span>
                    {order.customer_phone && (
                      <span className="text-gray-500 font-mono block text-[10px]">{order.customer_phone}</span>
                    )}
                  </div>
                )}
              </td>
              <td className="py-2.5 px-3 text-gray-400 text-xs">
                {order.order_type === "pickup" ? (
                  <span className="py-0.5 px-2 bg-purple-900/40 border border-purple-700/50 text-purple-300 rounded-md text-[11px] font-bold inline-block">
                    {order.customer_address || "استلام محل"}
                  </span>
                ) : (
                  <>
                    {order.customer_zone && <div className="text-brand-red">{order.customer_zone}</div>}
                    {order.customer_address && <div className="whitespace-normal break-words leading-snug">{order.customer_address}</div>}
                  </>
                )}
              </td>
              <td className="py-2.5 px-3 text-center">
                <span className={`text-[10px] font-bold ${status.color}`}>{status.label}</span>
              </td>
              <td className="py-2.5 px-3 text-center">
                <LiveTimer order={order} nowMs={nowMs} urgentSecs={LATE_ORDER_SECS} />
              </td>
              <td className="py-2.5 px-3 text-center text-brand-red font-black font-mono text-sm">
                {(order.total || 0).toFixed(2)} ج.م
              </td>
              {/* CHANGED: "إضافة" removed (row click opens the order now). Keep the
                  pickup handover + cancel actions. stopPropagation so these buttons
                  don't also trigger the row's open-in-POS click. */}
              <td className="py-2.5 px-3" onClick={(e) => e.stopPropagation()}>
                <div className="flex items-center gap-1.5 justify-center">
                  {onHandover && order.order_type === "pickup" && canAddItems && (
                    <button
                      onClick={() => onHandover(order)}
                      className="py-1 px-2 bg-green-900/20 text-green-400 border border-green-800/40 hover:bg-green-900/40 rounded-lg text-[10px] font-bold flex items-center gap-0.5 transition-all"
                      title="تسليم العميل وتحصيل الدفع"
                    >
                      <HandCoins size={11} /> تسليم
                    </button>
                  )}
                  <ReprintButton order={order} onReprint={onReprint} printingId={printingId} />
                  <KitchenReprintButton order={order} />
                  <ConvertButton order={order} />
                  {canCancel && order.status !== "completed" && order.status !== "cancelled" && order.status !== "out_for_delivery" && (
                    <button
                      onClick={() => onCancel(order.id)}
                      className="py-1 px-2 bg-red-950/20 text-red-400 border border-red-900/30 hover:bg-red-950/40 rounded-lg text-[10px] font-bold transition-all"
                      title="إلغاء الطلب"
                    >
                      <X size={11} />
                    </button>
                  )}
                </div>
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
    );
  };

const TakeawayTable: React.FC<{ orders: any[]; onCancel: (id: number) => void; onResume: (o: any) => void; onReprint: (id: number) => void; printingId: number | null; canCancel: boolean }> =
  ({ orders, onCancel, onResume, onReprint, printingId, canCancel }) => (
    <table className="w-full text-sm">
      <thead>
        <tr className="bg-brand-card/80 text-gray-400 text-xs">
          <th className="py-2.5 px-3 text-right">#فاتورة</th>
          <th className="py-2.5 px-3 text-right">العناصر</th>
          <th className="py-2.5 px-3 text-center">الحالة</th>
          <th className="py-2.5 px-3 text-center">المتبقي للاستلام</th>
          <th className="py-2.5 px-3 text-center font-mono">الإجمالي</th>
          <th className="py-2.5 px-3 text-center">إجراء</th>
        </tr>
      </thead>
      <tbody>
        {orders.map((order, i) => {
          const status = STATUS_LABELS[order.status] || { label: order.status, color: "text-gray-400" };
          const canAddItems = order.status !== "completed" && order.status !== "cancelled";
          return (
            // CHANGED: whole row is now clickable → opens the order in POS, like dine-in.
            <tr
              key={order.id}
              onClick={() => canAddItems && onResume(order)}
              className={`border-t border-brand-border/20 transition-colors ${canAddItems ? "cursor-pointer hover:bg-brand-red/5" : ""} ${false ? "bg-red-900/40 border-red-700/50" : i % 2 === 0 ? "bg-brand-dark" : "bg-brand-card/20"}`}
              title={false ? "متأخر: أكثر من 45 دقيقة ولم يخرج للتوصيل" : canAddItems ? "افتح الطلب" : undefined}
            >
              <td className="py-2.5 px-3 text-gray-400 font-mono text-xs">#{order.invoice_no || order.id}</td>
              <td className="py-2.5 px-3 text-gray-400 text-xs">
                {(order.items || []).slice(0, 3).map((it: any, j: number) => (
                  <div key={j}>{it.product_name} ×{it.quantity}</div>
                ))}
                {(order.items || []).length > 3 && <div className="text-gray-600">+{order.items.length - 3} أخرى</div>}
              </td>
              <td className="py-2.5 px-3 text-center">
                <span className={`text-[10px] font-bold ${status.color}`}>{status.label}</span>
              </td>
              <td className="py-2.5 px-3 text-center">
                <CountdownTimer since={order.paid_at || order.created_at} windowSecs={TAKEAWAY_WINDOW_SECS} />
              </td>
              <td className="py-2.5 px-3 text-center text-brand-red font-black font-mono text-sm">
                {(order.total || 0).toFixed(2)} ج.م
              </td>
              {/* CHANGED: "إضافة" removed (row click opens the order). Keep cancel.
                  stopPropagation so the button doesn't trigger the row click. */}
              <td className="py-2.5 px-3 text-center" onClick={(e) => e.stopPropagation()}>
                <ReprintButton order={order} onReprint={onReprint} printingId={printingId} />
                <KitchenReprintButton order={order} />
                <ConvertButton order={order} />
                {canCancel && order.status !== "completed" && order.status !== "cancelled" && (
                  <button
                    onClick={() => onCancel(order.id)}
                    className="py-1 px-2 bg-red-950/20 text-red-400 border border-red-900/30 hover:bg-red-950/40 rounded-lg text-[10px] font-bold transition-all"
                    title="إلغاء الطلب"
                  >
                    <X size={11} />
                  </button>
                )}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );

// ─── Order history / archive ──────────────────────────────────────────────────

const HISTORY_STATUS: Record<string, { label: string; color: string }> = {
  completed: { label: "مكتمل", color: "text-green-400 bg-green-900/20 border-green-800/30" },
  cancelled: { label: "ملغي",  color: "text-red-400 bg-red-900/20 border-red-800/30" },
};

/** Local time "HH:MM" for an ISO datetime string. */
function formatClock(dateStr: string | null): string {
  if (!dateStr) return "—";
  const d = new Date(dateStr);
  if (isNaN(d.getTime())) return "—";
  return d.toLocaleTimeString("ar-EG", { hour: "2-digit", minute: "2-digit" });
}

const HistoryTable: React.FC<{ orders: any[]; onReprint: (id: number) => void; printingId: number | null; onRefund: (id: number) => void }> = ({ orders, onReprint, printingId, onRefund }) => (
  <table className="w-full text-sm">
    <thead>
      <tr className="bg-brand-card/80 text-gray-400 text-xs">
        <th className="py-2.5 px-3 text-right">#فاتورة</th>
        <th className="py-2.5 px-3 text-right">النوع</th>
        <th className="py-2.5 px-3 text-right">العناصر</th>
        <th className="py-2.5 px-3 text-center">الحالة</th>
        <th className="py-2.5 px-3 text-center">الوقت</th>
        <th className="py-2.5 px-3 text-center font-mono">الإجمالي</th>
        <th className="py-2.5 px-3 text-center">نسخة</th>
        <th className="py-2.5 px-3 text-center">استرجاع</th>
      </tr>
    </thead>
    <tbody>
      {orders.map((order, i) => {
        const t = ORDER_TYPE_LABELS[order.order_type] || ORDER_TYPE_LABELS.takeaway;
        const st = HISTORY_STATUS[order.status] || { label: order.status, color: "text-gray-400" };
        return (
          <tr key={order.id} className={`border-t border-brand-border/20 ${i % 2 === 0 ? "bg-brand-dark" : "bg-brand-card/20"}`}>
            <td className="py-2.5 px-3 text-gray-400 font-mono text-xs">#{order.invoice_no || order.id}</td>
            <td className="py-2.5 px-3">
              <span className={`inline-block text-[10px] font-bold px-2 py-0.5 rounded-full border ${t.color}`}>{t.label}</span>
            </td>
            <td className="py-2.5 px-3 text-gray-400 text-xs">
              {(order.items || []).slice(0, 2).map((it: any, j: number) => (
                <div key={j}>{it.product_name} ×{it.quantity}</div>
              ))}
              {(order.items || []).length > 2 && <div className="text-gray-600">+{order.items.length - 2} أخرى</div>}
            </td>
            <td className="py-2.5 px-3 text-center">
              <span className={`inline-block text-[10px] font-bold px-2 py-0.5 rounded-full border ${st.color}`}>{st.label}</span>
            </td>
            <td className="py-2.5 px-3 text-center text-gray-400 font-mono text-xs">{formatClock(order.paid_at || order.created_at)}</td>
            <td className="py-2.5 px-3 text-center text-brand-red font-black font-mono text-sm">
              {(order.total || 0).toFixed(2)} ج.م
            </td>
            <td className="py-2.5 px-3 text-center"><ReprintButton order={order} onReprint={onReprint} printingId={printingId} /></td>
            <td className="py-2.5 px-3 text-center">
              {/* M8: a completed order can still be refunded/voided, manager-gated,
                  with a reversing ledger entry — same path as an in-flight cancel. */}
              {order.status === "completed" && (
                <button
                  onClick={() => onRefund(order.id)}
                  className="min-h-11 min-w-11 px-2.5 bg-amber-950/20 text-amber-400 border border-amber-900/30 hover:bg-amber-950/40 rounded-lg text-[10px] font-bold flex items-center justify-center mx-auto transition-all"
                  title="استرجاع طلب مكتمل (موافقة مدير مطلوبة)"
                >
                  <RotateCcw size={14} />
                </button>
              )}
            </td>
          </tr>
        );
      })}
    </tbody>
  </table>
);

// ─── Main View ────────────────────────────────────────────────────────────────

export const TrackingView: React.FC<TrackingViewProps> = ({ onResumeOrder, onHandoverOrder }) => {
  const [orders, setOrders] = useState<any[]>([]);
  const [printingId, setPrintingId] = useState<number | null>(null);
  const printLock = React.useRef(false);
  const [printNotice, setPrintNotice] = useState("");
  const [historyDate, setHistoryDate] = useState(() => {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  });
  useEffect(() => {
    if (!printNotice) return;
    const t = setTimeout(() => setPrintNotice(""), 5000);
    return () => clearTimeout(t);
  }, [printNotice]);
  const handleReprint = async (orderId: number) => {
    if (printLock.current) return;
    printLock.current = true;
    setPrintingId(orderId); setPrintNotice("");
    try {
      await bridge.call("reprint_receipt", { order_id: orderId });
      setPrintNotice("تم إرسال نسخة للطابعة");
    } catch (e: any) {
      setPrintNotice(e.message || "تعذر طباعة النسخة. افحص الطابعة والورق");
    } finally { printLock.current = false; setPrintingId(null); }
  };
  const [history, setHistory] = useState<any[]>([]);
  const [loading, setLoading] = useState(false);
  const [filterType, setFilterType] = useState<string>("all");
  const isHistory = filterType === "history";

  // Cancel dialog state
  const [showCancelDialog, setShowCancelDialog] = useState(false);
  const [pendingCancelOrderId, setPendingCancelOrderId] = useState<number | null>(null);

  // Customer history modal
  const [historyCustomerId, setHistoryCustomerId] = useState<number | null>(null);
  const [historyCustomerName, setHistoryCustomerName] = useState<string | undefined>();


  const fetchOrders = useCallback(async () => {
    setLoading(true);
    try {
      const res = await bridge.call("get_active_orders");
      const stamp = Date.now();
      setOrders((res || []).map((o: any) => ({ ...o, _fetched_at: stamp })));
    } catch (e) {
      console.error(e);
    } finally {
      setLoading(false);
    }
  }, []);

  const fetchHistory = useCallback(async () => {
    try {
      const res = await bridge.call("get_order_history", { date: historyDate });
      setHistory(res || []);
    } catch (e) {
      console.error(e);
    }
  }, [historyDate]);

  // Keep polling active orders even while viewing history — that poll also runs
  // the backend's takeaway auto-close sweep, so the archive stays current.
  useEffect(() => {
    fetchOrders();
    const id = setInterval(fetchOrders, 30_000);
    return () => clearInterval(id);
  }, [fetchOrders]);

  // Item 13: the backend pushes a signal whenever any terminal creates or
  // changes an order, so this screen updates instantly (the 30s poll stays as
  // a safety net for a dropped signal).
  useEffect(() => {
    const onOrdersChanged = () => {
      fetchOrders();
      if (isHistory) fetchHistory();
    };
    bridge.subscribe("ordersChanged", onOrdersChanged);
    return () => bridge.unsubscribe("ordersChanged", onOrdersChanged);
  }, [fetchOrders, fetchHistory, isHistory]);

  useEffect(() => {
    if (!isHistory) return;
    fetchHistory();
    const id = setInterval(fetchHistory, 30_000);
    return () => clearInterval(id);
  }, [isHistory, fetchHistory]);

  const filteredOrders =
    filterType === "all" ? orders : orders.filter((o) => o.order_type === filterType);

  // Group by type for display
  const byType: Record<string, any[]> = {};
  for (const o of filteredOrders) {
    if (!byType[o.order_type]) byType[o.order_type] = [];
    byType[o.order_type].push(o);
  }

  const [convertOrder, setConvertOrder] = useState<any>(null);
  useEffect(() => {
    const h = (e: any) => setConvertOrder(e.detail);
    window.addEventListener("convert-order", h);
    return () => window.removeEventListener("convert-order", h);
  }, []);

  const handleCancelClick = (orderId: number) => {
    setPendingCancelOrderId(orderId);
    setShowCancelDialog(true);
  };

  const handleResume = async (order: any) => {
    try {
      await bridge.call("load_order", { order_id: order.id });
      onResumeOrder?.(order);
    } catch (e: any) {
      alert("فشل تحميل الطلب: " + e.message);
    }
  };

  const TYPE_ORDER = ["dine_in", "delivery", "pickup", "takeaway"];
  const displayTypes = filterType === "all" ? TYPE_ORDER : [filterType];

  if (loading && orders.length === 0) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center text-white space-y-2 h-[calc(100vh-64px)]">
        <Loader2 className="animate-spin text-brand-red" size={32} />
        <p className="text-gray-400 text-xs">جاري تحميل الطلبات...</p>
      </div>
    );
  }

  return (
    <div className="flex-1 overflow-y-auto p-4 space-y-5 h-[calc(100vh-64px)] bg-brand-dark">
      {convertOrder && (
        <ConvertOrderDialog
          order={convertOrder}
          onClose={() => setConvertOrder(null)}
          onDone={() => { setConvertOrder(null); fetchOrders(); }}
        />
      )}
      {/* Header */}
      <div className="flex justify-between items-center">
        <div className="flex items-center gap-3">
          <div className="h-10 w-10 rounded-2xl bg-brand-red/10 text-brand-red flex items-center justify-center">
            {isHistory ? <Archive size={20} /> : <Eye size={20} />}
          </div>
          <div>
            <h2 className="text-xl font-black text-white">{isHistory ? "سجل الأوردرات" : "متابعة الطلبات النشطة"}</h2>
            <p className="text-xs text-gray-400">
              {isHistory ? `${history.length} طلب في السجل` : `${filteredOrders.length} طلب نشط`}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {[
            { id: "all", label: "الكل" },
            { id: "dine_in", label: "صالة" },
            { id: "takeaway", label: "تيك أواي" },
            { id: "delivery", label: "دليفري" },
            { id: "pickup", label: "استلام محل" },
          ].map((f) => (
            <button
              key={f.id}
              onClick={() => setFilterType(f.id)}
              className={`py-1.5 px-3 rounded-xl text-xs font-bold border transition-all ${
                filterType === f.id
                  ? "bg-brand-red/10 border-brand-red text-brand-red"
                  : "bg-brand-card border-brand-border/40 text-gray-400 hover:text-white"
              }`}
            >
              {f.label}
            </button>
          ))}
          {/* Archive tab — finished orders of all types */}
          <div className="w-px h-6 bg-brand-border/40 mx-1" />
          <button
            onClick={() => setFilterType("history")}
            className={`py-1.5 px-3 rounded-xl text-xs font-bold border transition-all flex items-center gap-1.5 ${
              isHistory
                ? "bg-brand-red/10 border-brand-red text-brand-red"
                : "bg-brand-card border-brand-border/40 text-gray-400 hover:text-white"
            }`}
          >
            <Archive size={13} />
            سجل الأوردرات
          </button>
          <button
            onClick={isHistory ? fetchHistory : fetchOrders}
            className={`p-2 bg-brand-card border border-brand-border/40 hover:border-brand-red text-gray-400 hover:text-brand-red rounded-xl transition-all ${loading ? "animate-spin" : ""}`}
          >
            <RefreshCw size={16} />
          </button>
        </div>
      </div>

      {printNotice && <div role="status" className="p-3 rounded-xl border border-brand-border text-sm text-white">{printNotice}</div>}
      {isHistory && <label className="flex items-center gap-3 text-sm text-gray-300">تاريخ الطلبات
        <input type="date" aria-label="تاريخ الطلبات" value={historyDate} onChange={(e) => { if (e.target.value) setHistoryDate(e.target.value); }} className="bg-brand-card border border-brand-border rounded-xl px-3 py-2" />
      </label>}
      {/* Body: archive (finished orders) or active orders by type */}
      {isHistory ? (
        history.length === 0 ? (
          <div className="py-20 text-center text-gray-500">
            <Archive size={48} className="mx-auto mb-3 text-brand-border/30" />
            <p>لا توجد طلبات في هذا التاريخ</p>
          </div>
        ) : (
          <div className="rounded-2xl border border-brand-border/40 overflow-hidden">
            <div className="px-4 py-2.5 flex items-center gap-2 border-b border-brand-border/30 text-gray-300 bg-brand-card/40">
              <Archive size={15} />
              <span className="font-bold text-sm">كل الطلبات المنتهية</span>
              <span className="ml-auto bg-black/20 text-xs font-bold px-2 py-0.5 rounded-full">{history.length}</span>
            </div>
            <HistoryTable orders={history} onReprint={handleReprint} printingId={printingId} onRefund={handleCancelClick} />
          </div>
        )
      ) : filteredOrders.length === 0 ? (
        <div className="py-20 text-center text-gray-500">
          <Eye size={48} className="mx-auto mb-3 text-brand-border/30" />
          <p>لا توجد طلبات نشطة حالياً</p>
        </div>
      ) : (
        displayTypes.map((type) => {
          const typeOrders = byType[type];
          if (!typeOrders || typeOrders.length === 0) return null;
          const typeInfo = ORDER_TYPE_LABELS[type] || ORDER_TYPE_LABELS.takeaway;
          const TypeIcon = typeInfo.icon;
          return (
            <div key={type} className="rounded-2xl border border-brand-border/40 overflow-hidden">
              <div className={`px-4 py-2.5 flex items-center gap-2 border-b border-brand-border/30 ${typeInfo.color}`}>
                <TypeIcon size={15} />
                <span className="font-bold text-sm">{typeInfo.label}</span>
                <span className="ml-auto bg-black/20 text-xs font-bold px-2 py-0.5 rounded-full">{typeOrders.length}</span>
              </div>
              {(type === "dine_in") && (
                <DineInTable
                  orders={typeOrders}
                  onReprint={handleReprint} printingId={printingId}
                  onResume={handleResume}
                  onCancel={handleCancelClick}
                  canCancel
                />
              )}
              {(type === "delivery" || type === "pickup") && (
                <DeliveryPickupTable
                  orders={typeOrders}
                  onReprint={handleReprint} printingId={printingId}
                  onCancel={handleCancelClick}
                  onResume={handleResume}
                  canCancel
                  onHandover={onHandoverOrder}
                  onViewCustomer={(order: any) => {
                    setHistoryCustomerId(order.customer_id || null);
                    setHistoryCustomerName(order.customer_name || undefined);
                  }}
                />
              )}
              {type === "takeaway" && (
                <TakeawayTable
                  orders={typeOrders}
                  onReprint={handleReprint} printingId={printingId}
                  onCancel={handleCancelClick}
                  onResume={handleResume}
                  canCancel
                />
              )}
            </div>
          );
        })
      )}

      {/* Cancel/Refund Dialog — cashier stays logged in; a manager types their
          PIN and the reason. The PIN identifies which manager approved. The
          target order may be a live one (in `orders`) or, for M8, an already
          completed one found only in `history`. */}
      {(() => {
        const pendingOrder =
          orders.find((o: any) => o.id === pendingCancelOrderId) ||
          history.find((o: any) => o.id === pendingCancelOrderId);
        const isRefund = pendingOrder?.status === "completed";
        return (
          <ManagerApprovalDialog
            isOpen={showCancelDialog}
            title={isRefund ? "استرجاع طلب مكتمل" : "إلغاء الطلب"}
            subtitle={pendingCancelOrderId ? `الطلب رقم ${pendingOrder?.invoice_no || pendingCancelOrderId}` : undefined}
            reasonLabel={isRefund ? "سبب الاسترجاع (مطلوب)" : "سبب الإلغاء (مطلوب)"}
            confirmLabel={isRefund ? "تأكيد الاسترجاع" : "تأكيد الإلغاء"}
            onClose={() => setShowCancelDialog(false)}
            onConfirm={async (pin, reason) => {
              if (!pendingCancelOrderId) return;
              try {
                await bridge.call("cancel_order", {
                  order_id: pendingCancelOrderId,
                  manager_pin: pin,
                  reason,
                });
              } catch (e: any) {
                return "فشل الإلغاء: " + e.message;
              }
              setShowCancelDialog(false);
              fetchOrders();
              if (isHistory) fetchHistory();
            }}
          />
        );
      })()}

      {/* Customer History Modal */}
      {historyCustomerId !== null && (
        <CustomerHistoryModal
          customerId={historyCustomerId}
          customerName={historyCustomerName}
          onClose={() => {
            setHistoryCustomerId(null);
            setHistoryCustomerName(undefined);
          }}
        />
      )}
    </div>
  );
};
