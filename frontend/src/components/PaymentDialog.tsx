import React, { useState, useEffect } from "react";
import { onlineFee } from "../utils/onlineFee";
import { X, Check, Wallet, CreditCard, Globe, CornerDownLeft } from "lucide-react";
import { Numpad } from "./Numpad";

interface PaymentDialogProps {
  isOpen: boolean;
  onClose: () => void;
  total: number;
  orderType?: string;
  onConfirm: (method: string, amountPaid: number, change: number, tipAmount: number) => void | Promise<void>;
}


export const PaymentDialog: React.FC<PaymentDialogProps> = ({
  isOpen,
  onClose,
  total,
  orderType,
  onConfirm
}) => {
  const submitting = React.useRef(false);
  const [busy, setBusy] = useState(false);
  const submit = async (action: () => void | Promise<void>) => {
    if (submitting.current) return;
    submitting.current = true;
    setBusy(true);
    try { await action(); }
    finally { submitting.current = false; setBusy(false); }
  };
  const [method, setMethod] = useState("cash");
  const [cashReceived, setCashReceived] = useState("");
  const [change, setChange] = useState(0);
  // M8: optional gratuity, kept out of the bill total — tracked and reported
  // separately so it is never counted as revenue.
  const [tipInput, setTipInput] = useState("");
  const tipAmount = Math.max(0, parseFloat(tipInput) || 0);
  // Item 8: paying online adds +5 (bill up to 500) or +10 (above 500). The
  // backend recomputes the same fee.
  const onlineFeeAmt = method === "online" ? onlineFee(total) : 0;
  const dueTotal = total + onlineFeeAmt + tipAmount;

  useEffect(() => {
    const received = parseFloat(cashReceived) || 0;
    if (received >= dueTotal) {
      setChange(received - dueTotal);
    } else {
      setChange(0);
    }
  }, [cashReceived, dueTotal]);

  // CHANGED: reset payment inputs every time the dialog opens, so the previous
  // payment's amount/method doesn't carry over to the next order (e.g. 250 paid
  // before showing up again as "amount paid" on a new 500 bill). The Enter-to-
  // confirm shortcut keeps working, but cash must be entered explicitly.
  useEffect(() => {
    if (isOpen) {
      setMethod("cash");
      setCashReceived("");
      setChange(0);
      setTipInput("");
    }
  }, [isOpen]);

  const handleQuickCash = (amt: number) => {
    setCashReceived(amt.toString());
  };

  const handlePayConfirm = () => {
    const received = method === "cash" ? Number(cashReceived) : dueTotal;
    if (method === "cash" && (!cashReceived.trim() || !Number.isFinite(received) || received < 0)) {
      alert("أدخل المبلغ النقدي المستلم");
      return;
    }
    if (method === "cash" && received < dueTotal) {
      alert("المبلغ المدفوع أقل من إجمالي الطلب والإكرامية");
      return;
    }
    const finalChange = method === "cash" ? (received - dueTotal) : 0;
    void submit(() => onConfirm(method, received, finalChange, tipAmount));
  };

  // CHANGED: press Enter to confirm the payment
  useEffect(() => {
    if (!isOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Enter") {
        e.preventDefault();
        handlePayConfirm();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen, method, cashReceived, total, dueTotal, tipAmount]);

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 backdrop-blur-md" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="w-full max-w-4xl mx-4 bg-brand-surface border border-brand-border rounded-3xl overflow-hidden shadow-2xl animate-in fade-in zoom-in duration-200 flex flex-col md:flex-row">
        
        {/* Right side: Payment parameters & Keyboard */}
        <div className="flex-1 p-6 flex flex-col justify-between border-l border-brand-border/60">
          <div>
            <div className="flex justify-between items-center mb-6">
              <h3 className="font-bold text-xl text-brand-red">تسوية وإغلاق الفاتورة</h3>
              <button
                onClick={onClose}
                className="text-gray-400 hover:text-white h-11 w-11 flex items-center justify-center rounded-lg hover:bg-brand-border/30 active:bg-brand-border/50 md:hidden"
              >
                <X size={20} />
              </button>
            </div>

            {/* Payment Method Selector */}
            <div className={`grid grid-cols-3 gap-3 mb-3 `}>
              <button
                type="button"
                onClick={() => {
                  setMethod("cash");
                  setCashReceived("");
                }}
                className={`py-4 rounded-2xl border font-bold flex flex-col items-center justify-center gap-2 transition-all ${
                  method === "cash"
                    ? "bg-brand-red/10 border-brand-red text-brand-red"
                    : "bg-brand-card border-brand-border/50 text-gray-400 hover:text-white"
                }`}
              >
                <Wallet size={24} />
                <span>نقدي (كاش)</span>
              </button>
              <button
                type="button"
                disabled={orderType === "delivery"}
                onClick={() => {
                  setMethod("visa");
                  setCashReceived(dueTotal.toString());
                }}
                className={`py-4 rounded-2xl border font-bold flex flex-col items-center justify-center gap-2 transition-all ${
                  orderType === "delivery"
                    ? "opacity-40 cursor-not-allowed bg-brand-card border-brand-border/50 text-gray-500"
                    : method === "visa"
                      ? "bg-brand-red/10 border-brand-red text-brand-red"
                      : "bg-brand-card border-brand-border/50 text-gray-400 hover:text-white"
                }`}
              >
                <CreditCard size={24} />
                <span>بطاقة فيزا</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  setMethod("online");
                  setCashReceived(dueTotal.toString());
                }}
                className={`py-4 rounded-2xl border font-bold flex flex-col items-center justify-center gap-2 transition-all ${
                  method === "online"
                    ? "bg-brand-red/10 border-brand-red text-brand-red"
                    : "bg-brand-card border-brand-border/50 text-gray-400 hover:text-white"
                }`}
              >
                <Globe size={24} />
                <span>دفع أونلاين</span>
              </button>
            </div>

            {/* M8: optional tip — on top of the bill, never mixed into it */}
            {(
              <div className="flex items-center gap-2 text-sm mb-4">
                <label htmlFor="tip-amount" className="text-gray-400">إكرامية (اختياري):</label>
                <input
                  id="tip-amount"
                  type="number" step="0.01" min="0" value={tipInput}
                  onChange={(e) => setTipInput(e.target.value)}
                  placeholder="0"
                  className="w-24 bg-brand-card border border-brand-border/50 rounded-lg p-1.5 text-white font-mono text-left"
                />
                <span className="text-gray-500">ج.م</span>
              </div>
            )}

            {/* Cash Calculations */}
            {method === "cash" && (
              <div className="space-y-4 mb-6">
                <div>
                  <label className="text-gray-400 text-sm block mb-1">فئات سريعة:</label>
                  <div className="flex gap-2">
                    {[dueTotal, 50, 100, 200, 500].map((amt) => {
                      const roundedAmt = Math.ceil(amt);
                      if (roundedAmt < dueTotal && amt !== dueTotal) return null;
                      return (
                        <button
                          key={amt}
                          type="button"
                          onClick={() => handleQuickCash(roundedAmt)}
                          className="flex-1 min-h-[44px] py-2 px-1 text-sm font-semibold rounded-lg bg-brand-card border border-brand-border/40 hover:border-brand-red text-white btn-hover-active"
                        >
                          {roundedAmt} ج.م
                        </button>
                      );
                    })}
                  </div>
                </div>
              </div>
            )}
          </div>

          <div className="w-full">
            <button
              type="button"
              disabled={busy}
              onClick={handlePayConfirm}
              className="w-full h-16 disabled:opacity-40 disabled:cursor-not-allowed rounded-2xl bg-brand-teal text-white hover:bg-opacity-90 font-bold text-xl flex items-center justify-center gap-2 active:translate-y-0.5 shadow-lg btn-hover-active"
            >
              <Check size={24} />
              إنهاء وتأكيد الدفع ({dueTotal.toFixed(2)} ج.م)
              <span className="flex items-center gap-1 text-sm font-semibold opacity-80 bg-white/15 px-2 py-1 rounded-lg">
                <CornerDownLeft size={16} />
                Enter
              </span>
            </button>
          </div>
        </div>

        {/* Left side: Totals summary and numeric entry */}
        <div className="w-full md:w-96 p-6 bg-brand-card flex flex-col justify-between">
          <div className="hidden md:flex justify-end mb-4">
            <button
              onClick={onClose}
              className="text-gray-400 hover:text-white h-11 w-11 flex items-center justify-center rounded-lg hover:bg-brand-border/30 active:bg-brand-border/50"
            >
              <X size={20} />
            </button>
          </div>

          <div className="space-y-4 mb-6 bg-brand-surface/40 p-5 rounded-2xl border border-brand-border/30">
            <div className="flex justify-between items-center text-gray-400">
              <span>إجمالي الطلب:</span>
              <span className="text-xl font-bold text-white">{total.toFixed(2)} ج.م</span>
            </div>
            {onlineFeeAmt > 0 && (
              <div className="flex justify-between items-center text-gray-400">
                <span>رسوم الدفع أونلاين:</span>
                <span className="text-xl font-bold text-brand-red">+{onlineFeeAmt.toFixed(2)} ج.م</span>
              </div>
            )}
            {tipAmount > 0 && (
              <div className="flex justify-between items-center text-gray-400">
                <span>إكرامية:</span>
                <span className="text-xl font-bold text-white">{tipAmount.toFixed(2)} ج.م</span>
              </div>
            )}
            {method === "cash" && (
              <>
                <div className="flex justify-between items-center text-gray-400">
                  <span>المبلغ المدفوع:</span>
                  <span className="text-2xl font-black text-brand-red">
                    {(parseFloat(cashReceived) || 0).toFixed(2)} ج.م
                  </span>
                </div>
                <div className="h-px bg-brand-border/60" />
                <div className="flex justify-between items-center">
                  <span className="text-gray-300 font-bold">المتبقي (الفكة):</span>
                  <span className="text-2xl font-black text-brand-teal">
                    {change.toFixed(2)} ج.م
                  </span>
                </div>
              </>
            )}
          </div>

          {method === "cash" ? (
            <Numpad
              value={cashReceived}
              onChange={(val) => {
                if (val.includes("..")) return;
                setCashReceived(val);
              }}
            />
          ) : (
            <div className="flex-1 flex flex-col justify-center items-center text-center p-8 border-2 border-dashed border-brand-border/50 rounded-2xl">
              <CreditCard size={48} className="text-brand-red mb-3 animate-pulse" />
              <p className="text-gray-300 font-medium">سيتم تحصيل كامل المبلغ</p>
              <p className="text-3xl font-black text-white mt-2">{dueTotal.toFixed(2)} ج.م</p>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
