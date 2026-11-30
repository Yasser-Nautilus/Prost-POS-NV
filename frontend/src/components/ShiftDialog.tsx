import React, { useState, useEffect, useCallback } from "react";
import { X, Calendar, Plus, Power, Loader2, Printer, CheckCircle2, Circle, ArrowLeftRight, ArrowRight } from "lucide-react";
import { bridge, type CashierSession, type SessionStation } from "../bridge";
import { PinDialog } from "./PinDialog";
import { CloseSessionDialog } from "../views/SessionsView";

interface ShiftDialogProps {
  isOpen: boolean;
  onClose: () => void;
  currentUser: any;
  onShiftStatusChange: () => void;
}

export const ShiftDialog: React.FC<ShiftDialogProps> = ({
  isOpen,
  onClose,
  currentUser,
  onShiftStatusChange
}) => {
  const [activeShift, setActiveShift] = useState<any>(null);
  const [summary, setSummary] = useState<any>(null);
  // Item 9: when there is no open shift we must say whether the day is still
  // open (just open your drawer) or already closed (a manager must open a new day).
  const [lastDay, setLastDay] = useState<any>(null);
  const [expenses, setExpenses] = useState<any[]>([]);
  const [loading, setLoading] = useState(false);
  const [summaryPrinted, setSummaryPrinted] = useState(false);
  const [cashSession, setCashSession] = useState<CashierSession | null>(null);
  const [sessionLoaded, setSessionLoaded] = useState(false);
  const [station, setStation] = useState<SessionStation | "">("");
  const [openingCash, setOpeningCash] = useState("");
  const [openingError, setOpeningError] = useState("");

  // New Expense form — categories must match backend: supplies | delivery_fees | other
  const [expAmount, setExpAmount] = useState("");
  const [expDesc, setExpDesc] = useState("");
  const [expCat, setExpCat] = useState("supplies");

  // PIN gate for close shift (all roles must provide manager PIN per backend)
  const [showPinGate, setShowPinGate] = useState(false);
  // Cashier counts and closes their own drawer (blind count)
  const [showCloseDrawer, setShowCloseDrawer] = useState(false);

  // PIN gate for expense entry — only shown when current user is not manager/admin
  const [showExpensePin, setShowExpensePin] = useState(false);
  const [pendingExpense, setPendingExpense] = useState<{ amount: number; description: string; category: string } | null>(null);

  // Escape closes the dialog, unless a nested dialog is open (it handles its own).
  useEffect(() => {
    if (!isOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      if (showPinGate || showCloseDrawer || showExpensePin) return;
      onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isOpen, onClose, showPinGate, showCloseDrawer, showExpensePin]);


  // Shift transfer (نقل وردية) — manager hands the shift to another cashier
  const [showTransferPin, setShowTransferPin] = useState(false);
  const [showTransfer, setShowTransfer] = useState(false);
  const [transferPin, setTransferPin] = useState("");
  const [transferUsers, setTransferUsers] = useState<any[]>([]);
  const [transferTarget, setTransferTarget] = useState("");

  const isManagerOrAbove = currentUser?.role === "manager" || currentUser?.role === "admin";

  const fetchShiftData = useCallback(async () => {
    setLoading(true);
    try {
      const shift = await bridge.call("get_active_shift");
      setActiveShift(shift);
      const sessions = shift ? await bridge.sessionGetActive(shift.id) : [];
      setCashSession(sessions.find((s) => s.user_id === currentUser?.id) || null);
      setSessionLoaded(true);

      if (shift) {
        setLastDay(null);
        // Bridge auto-resolves shift_id from active shift when not passed
        const sumData = await bridge.call("get_shift_summary");
        setSummary(sumData);

        const expData = await bridge.call("get_expenses");
        setExpenses(expData || []);
      } else {
        setSummary(null);
        setExpenses([]);
        const last = await bridge.sessionLastDay().catch(() => null);
        setLastDay(last?.day ?? null);
      }
    } catch (e) {
      console.error(e);
    } finally {
      setLoading(false);
    }
  }, [currentUser?.id]);

  useEffect(() => {
    if (isOpen) {
      setSessionLoaded(false);
      setOpeningError("");
      setStation("");
      setOpeningCash("");
      fetchShiftData();
      setSummaryPrinted(false); // Reset print status when dialog opens
    }
  }, [isOpen, fetchShiftData]);

  if (!isOpen) return null;

  const handleAddExpense = async (e: React.FormEvent) => {
    e.preventDefault();
    const amount = parseFloat(expAmount);
    if (isNaN(amount) || amount <= 0 || !expDesc) return;

    if (!isManagerOrAbove) {
      // Cashier: collect manager PIN before submitting
      setPendingExpense({ amount, description: expDesc, category: expCat });
      setShowExpensePin(true);
      return;
    }

    try {
      // Manager/admin: backend accepts no PIN when current_user is manager_or_above
      await bridge.call("add_expense", {
        amount,
        description: expDesc,
        category: expCat,   // must be: supplies | delivery_fees | other
      });
      setExpAmount("");
      setExpDesc("");
      fetchShiftData();
    } catch (err: any) {
      alert("فشل إضافة المصروف: " + err.message);
    }
  };

  const handleExpensePinConfirmed = async (_managerUser: any, rawPin: string) => {
    if (!pendingExpense) return;
    try {
      await bridge.call("add_expense", {
        amount: pendingExpense.amount,
        description: pendingExpense.description,
        category: pendingExpense.category,
        manager_pin: rawPin,
      });
      setExpAmount("");
      setExpDesc("");
      setPendingExpense(null);
      fetchShiftData();
    } catch (err: any) {
      alert("فشل إضافة المصروف: " + err.message);
    }
  };

  const openingAmount = Number(openingCash);
  const validOpeningCash = /^\d+(?:\.\d{1,2})?$/.test(openingCash)
    && Number.isFinite(openingAmount) && openingAmount >= 0;

  const handleOpenShift = async () => {
    if (!station || !validOpeningCash || loading) return;
    setLoading(true);
    setOpeningError("");
    let day = activeShift;
    try {
      // Day and drawer are distinct. Ask for the physical station and actual
      // float explicitly; never create a silent zero-float ALL session.
      if (!day) {
        day = await bridge.call("open_shift");
        setActiveShift(day);
      }
      const session = await bridge.sessionOpen({
        day_id: day.id,
        station,
        opening_float_egp: openingAmount,
      });
      setCashSession(session);
      onShiftStatusChange();
      await fetchShiftData();
    } catch (err: any) {
      setOpeningError(day
        ? "يوم العمل مفتوح، لكن لم يتم فتح درجك. صحح البيانات أو تعارض المحطة ثم أعد المحاولة: " + err.message
        : "فشل فتح يوم العمل: " + err.message);
      // A session conflict must not be reported as success or open another day.
      onShiftStatusChange();
      await fetchShiftData();
    } finally {
      setLoading(false);
    }
  };

  const openingControls = (
    <div className="space-y-3 w-full" dir="rtl">
      <label className="block text-sm text-gray-300">
        محطة الدرج
        <select aria-label="محطة الدرج" value={station}
          onChange={(e) => setStation(e.target.value as SessionStation)}
          className="mt-1 w-full bg-brand-card border border-brand-border rounded-lg p-2 text-white">
          <option value="">اختر المحطة...</option>
          <option value="ALL">الكل (كاونتر + توصيل)</option>
          <option value="COUNTER">كاونتر (محلي + تيك أواي)</option>
          <option value="DELIVERY">توصيل</option>
        </select>
      </label>
      <label className="block text-sm text-gray-300">
        النقد الموجود بالدرج عند الفتح (ج.م)
        <input aria-label="النقد الموجود بالدرج عند الفتح" type="text" inputMode="decimal"
          value={openingCash} onChange={(e) => setOpeningCash(e.target.value)} placeholder="0.00"
          className="mt-1 w-full bg-brand-card border border-brand-border rounded-lg p-2 text-white" />
      </label>
      <p className="text-xs text-gray-400">أدخل المبلغ الفعلي، حتى إن كان صفراً. لا تفتح درجاً يستخدمه كاشير آخر.</p>
      {openingError && <p role="alert" className="text-sm text-red-400">{openingError}</p>}
      <button data-enter-primary onClick={handleOpenShift}
        disabled={loading || !sessionLoaded || !station || !validOpeningCash}
        className="w-full py-3 px-4 bg-brand-red text-brand-dark font-bold rounded-xl disabled:opacity-50 flex items-center justify-center gap-2">
        {loading ? <Loader2 size={18} className="animate-spin" /> : <Power size={18} />}
        {activeShift ? "فتح درج الكاشير" : "فتح يوم العمل ودرج الكاشير"}
      </button>
    </div>
  );

  // For manager/admin: close directly; for cashier: require manager PIN
  const handleCloseShiftClick = () => {
    if (isManagerOrAbove) {
      // Manager can close directly — still needs to pass their own PIN or we skip
      // Per progress.md: close_shift requires manager_pin
      setShowPinGate(true);
    } else {
      setShowPinGate(true);
    }
  };

  const handlePrintSummary = async () => {
    if (!activeShift) return;
    try {
      setLoading(true);
      await bridge.call("print_shift_summary", { shift_id: activeShift.id });
      setSummaryPrinted(true);
      alert("تمت طباعة ملخص الوردية بنجاح!");
    } catch (err: any) {
      alert("فشل طباعة الملخص: " + err.message);
    } finally {
      setLoading(false);
    }
  };

  const performCloseShift = async (managerPin: string) => {
    try {
      setLoading(true);
      // Bridge auto-resolves shift_id from active shift
      await bridge.call("close_shift", { manager_pin: managerPin });
      onShiftStatusChange();
      fetchShiftData();
      onClose();
    } catch (err: any) {
      alert("فشل إغلاق الوردية: " + err.message);
    } finally {
      setLoading(false);
    }
  };

  // Open the transfer flow — manager PIN first, then the handover page.
  const openTransferWithPin = (rawPin: string) => {
    setTransferPin(rawPin);
    setShowTransferPin(false);
    setTransferTarget("");
    bridge
      .call("get_users_for_transfer")
      .then((users: any[]) => {
        // Only cashiers can take over a shift, and never the current holder.
        const cashiers = (users || []).filter(
          (u) => u.role === "cashier" && u.id !== activeShift?.opened_by
        );
        setTransferUsers(cashiers);
        setShowTransfer(true);
      })
      .catch((err: any) => alert("فشل تحميل المستخدمين: " + err.message));
  };

  const performTransfer = async () => {
    if (!transferTarget || !activeShift) return;
    try {
      setLoading(true);
      await bridge.call("transfer_shift", {
        from_user_id: activeShift.opened_by,
        to_user_id: parseInt(transferTarget, 10),
        manager_pin: transferPin,
      });
      setShowTransfer(false);
      setTransferPin("");
      onShiftStatusChange();
      fetchShiftData();
      onClose();
    } catch (err: any) {
      alert("فشل نقل الوردية: " + err.message);
    } finally {
      setLoading(false);
    }
  };

  const CATEGORY_LABELS: Record<string, string> = {
    supplies: "مستلزمات وخامات",
    delivery_fees: "رسوم توصيل",
    other: "مصروفات عامة",
  };

  return (
    <>
      <div className="fixed inset-0 z-40 flex items-center justify-center bg-black/75 backdrop-blur-md" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
        <div className="w-full max-w-4xl mx-4 bg-brand-surface border border-brand-border rounded-3xl max-h-[90vh] overflow-y-auto shadow-2xl animate-in fade-in zoom-in duration-200">

          {/* Header */}
          <div className="flex justify-between items-center px-6 py-4 border-b border-brand-border/60 bg-brand-card">
            <h3 className="font-bold text-lg text-brand-red flex items-center gap-2">
              <Calendar size={20} />
              إدارة وردية الصندوق
            </h3>
            <button
              onClick={onClose}
              className="text-gray-400 hover:text-white p-1 rounded-lg hover:bg-brand-border/30"
            >
              <X size={20} />
            </button>
          </div>

          {/* Body */}
          <div className="p-6 grid grid-cols-1 md:grid-cols-5 gap-6">

            {/* Right Panel: Shift Info & Financials (3 cols) */}
            <div className="md:col-span-3 space-y-6">
              {showTransfer ? (
                /* Shift transfer / handover page — manager only, printable reconciliation */
                <div className="space-y-5">
                  <div className="flex items-center justify-between">
                    <h4 className="font-bold text-brand-red flex items-center gap-2">
                      <ArrowLeftRight size={18} />
                      نقل وردية (تغيير الشفت)
                    </h4>
                    <button
                      onClick={() => setShowTransfer(false)}
                      className="text-gray-400 hover:text-white text-sm px-2 py-1 rounded-lg hover:bg-brand-border/30"
                    >
                      رجوع
                    </button>
                  </div>
                  {summary && (
                    <div className="grid grid-cols-2 gap-3">
                      <div className="bg-brand-card/40 p-3 rounded-xl border border-brand-border/30">
                        <span className="text-gray-400 text-xs block">إجمالي المبيعات</span>
                        <span className="text-xl font-black text-white mt-1 block">
                          {(summary.total_sales || 0).toFixed(2)} ج.م
                        </span>
                      </div>
                      <div className="bg-green-950/30 p-3 rounded-xl border border-green-800/30">
                        <span className="text-green-400 text-xs block font-semibold">مبيعات كاش فقط</span>
                        <span className="text-xl font-black text-green-300 mt-1 block">
                          {(summary.cash_sales || 0).toFixed(2)} ج.م
                        </span>
                      </div>
                      <div className="bg-brand-card/40 p-3 rounded-xl border border-brand-border/30">
                        <span className="text-gray-400 text-xs block">المصروفات الخارجة</span>
                        <span className="text-xl font-black text-red-400 mt-1 block">
                          {(summary.total_expenses || 0).toFixed(2)} - ج.م
                        </span>
                      </div>
                      <div className="bg-brand-card/40 p-3 rounded-xl border border-brand-border/30">
                        <span className="text-gray-400 text-xs block">إجمالي المعلق (غير مكيَّش)</span>
                        <span className="text-xl font-bold text-yellow-500 mt-1 block">
                          {((summary.pending_dinein || 0) + (summary.pending_kitchen || 0) + (summary.pending_delivery || 0)).toFixed(2)} ج.م
                        </span>
                      </div>
                      <div className="bg-brand-card p-4 rounded-xl border border-brand-red/30 col-span-2 bg-gradient-to-r from-brand-card to-brand-red/5">
                        <span className="text-brand-red text-xs block font-bold">المفروض تسليمه نقداً بالدرج</span>
                        <span className="text-3xl font-black text-brand-red mt-1 block">
                          {(summary.expected_cash || 0).toFixed(2)} ج.م
                        </span>
                      </div>
                    </div>
                  )}
                  <div>
                    <label className="text-gray-400 text-xs block mb-1">تسليم الوردية إلى الكاشير</label>
                    <select
                      value={transferTarget}
                      onChange={(e) => setTransferTarget(e.target.value)}
                      className="w-full bg-brand-card border border-brand-border/50 rounded-lg p-2.5 text-white focus:outline-none focus:border-brand-red"
                    >
                      <option value="">اختر الكاشير المستلم...</option>
                      {transferUsers.map((u) => (
                        <option key={u.id} value={u.id}>{u.display_name}</option>
                      ))}
                    </select>
                    {transferUsers.length === 0 && (
                      <span className="text-gray-500 text-xs italic mt-1 block">لا يوجد كاشير آخر متاح للاستلام.</span>
                    )}
                  </div>
                  <button
                    data-enter-primary
                    onClick={performTransfer}
                    disabled={!transferTarget || loading}
                    className="w-full py-3 bg-brand-red text-brand-dark hover:bg-opacity-90 font-bold rounded-xl flex items-center justify-center gap-2 active:translate-y-0.5 btn-hover-active disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    {loading ? <Loader2 size={18} className="animate-spin" /> : <ArrowRight size={18} />}
                    تأكيد النقل وطباعة التقرير
                  </button>
                </div>
              ) : activeShift ? (
                <>
                  {/* Shift Metadata */}
                  <div className="bg-brand-card p-4 rounded-2xl border border-brand-border/40 flex justify-between items-center">
                    <div>
                      <span className="text-gray-400 text-xs block">تاريخ وبداية الوردية</span>
                      <span className="text-white font-medium block mt-1">
                        {new Date(activeShift.opened_at).toLocaleString("ar-EG")}
                      </span>
                    </div>
                    <div className="py-1 px-3 bg-brand-teal/10 text-brand-teal rounded-lg font-bold text-sm">
                      نشطة حالياً
                    </div>
                  </div>

                  {sessionLoaded && (cashSession ? (
                    <div role="status" className="p-3 rounded-xl border border-brand-teal/40 text-brand-teal text-sm flex items-center justify-between gap-3">
                      <span>درجك مفتوح — {cashSession.station} #{cashSession.id}</span>
                      <button
                        onClick={() => setShowCloseDrawer(true)}
                        className="py-1.5 px-3 bg-brand-card border border-red-900/40 text-red-300 hover:border-red-500/60 font-bold rounded-lg text-xs flex items-center gap-1.5 active:translate-y-0.5"
                      >
                        <Power size={14} />
                        جرد وإغلاق الدرج
                      </button>
                    </div>
                  ) : (
                    <div className="p-4 rounded-xl border border-yellow-600/40 space-y-3">
                      <p className="text-yellow-400 text-sm">يوم العمل مفتوح، لكن يجب فتح درجك قبل قبول الدفع النقدي.</p>
                      {openingControls}
                    </div>
                  ))}

                  {/* Shift Stats Summary Grid */}
                  {summary && (
                    <div className="grid grid-cols-2 gap-4">
                      {/* Sales figures — manager/admin only. A cashier never sees these. */}
                      {isManagerOrAbove && (
                        <>
                          <div className="bg-brand-card/40 p-4 rounded-xl border border-brand-border/30">
                            <span className="text-gray-400 text-xs block">إجمالي المبيعات (كل الطرق)</span>
                            <span className="text-2xl font-black text-white mt-1 block">
                              {(summary.total_sales || 0).toFixed(2)} ج.م
                            </span>
                          </div>
                          <div className="bg-green-950/30 p-4 rounded-xl border border-green-800/30">
                            <span className="text-green-400 text-xs block font-semibold">مبيعات كاش فقط</span>
                            <span className="text-2xl font-black text-green-300 mt-1 block">
                              {(summary.cash_sales || 0).toFixed(2)} ج.م
                            </span>
                          </div>
                        </>
                      )}
                      {/* Expenses — the cashier is allowed to know how much he spent. */}
                      <div className="bg-brand-card/40 p-4 rounded-xl border border-brand-border/30">
                        <span className="text-gray-400 text-xs block">إجمالي المصروفات الخارجة</span>
                        <span className="text-2xl font-black text-red-400 mt-1 block">
                          {(summary.total_expenses || 0).toFixed(2)} - ج.م
                        </span>
                      </div>
                      {/* Pending (uncashed) orders — visible to the cashier. */}
                      <div className="bg-brand-card/40 p-4 rounded-xl border border-brand-border/30">
                        <span className="text-gray-400 text-xs block">إجمالي الأوردرات المعلقة (كل الأنواع)</span>
                        <span className="text-xl font-bold text-yellow-500 mt-1 block">
                          {((summary.pending_dinein || 0) + (summary.pending_kitchen || 0) + (summary.pending_delivery || 0)).toFixed(2)} ج.م
                        </span>
                      </div>
                      <div className="bg-brand-card/40 p-4 rounded-xl border border-brand-border/30">
                        <span className="text-gray-400 text-xs block">معلق طيارين (أوردرات مع السائقين ولم تُحصَّل)</span>
                        <span className="text-xl font-bold text-yellow-500 mt-1 block">
                          {(summary.pending_delivery || 0).toFixed(2)} ج.م
                        </span>
                      </div>

                      {isManagerOrAbove ? (
                        <div className="bg-brand-card p-4 rounded-xl border border-brand-red/30 col-span-2 flex justify-between items-center bg-gradient-to-r from-brand-card to-brand-red/5">
                          <div>
                            <span className="text-brand-red text-xs block font-bold">الكاش المتوقع بالدرج (كاش فقط — لا يشمل فيزا/أونلاين)</span>
                            <span className="text-3xl font-black text-brand-red mt-1 block">
                              {(summary.expected_cash || 0).toFixed(2)} ج.م
                            </span>
                          </div>
                          <div className="flex flex-col items-end gap-2">
                            {/* Print Summary — must be done before close shift */}
                            <button
                              onClick={handlePrintSummary}
                              disabled={loading || summaryPrinted}
                              className={`py-2 px-4 font-bold rounded-xl flex items-center gap-1.5 text-sm transition-all ${
                                summaryPrinted
                                  ? "bg-brand-teal/10 text-brand-teal border border-brand-teal/30 cursor-not-allowed"
                                  : "bg-brand-card border border-brand-red/30 text-brand-red hover:border-brand-red active:translate-y-0.5 btn-hover-active"
                              } disabled:opacity-60`}
                            >
                              {summaryPrinted ? <CheckCircle2 size={16} /> : <Printer size={16} />}
                              {summaryPrinted ? "تمت الطباعة" : "طباعة ملخص الوردية"}
                            </button>
                            {/* Shift transfer (نقل وردية) — hand the shift to another cashier */}
                            <button
                              onClick={() => setShowTransferPin(true)}
                              disabled={loading}
                              className="py-2 px-4 bg-brand-card border border-brand-teal/40 text-brand-teal hover:border-brand-teal font-bold rounded-xl flex items-center gap-1.5 text-sm active:translate-y-0.5 btn-hover-active disabled:opacity-60"
                            >
                              <ArrowLeftRight size={16} />
                              نقل وردية
                            </button>

                            {/* Close prerequisites checklist */}
                            {(() => {
                              const hasNoOpenOrders =
                                ((summary?.pending_dinein || 0) + (summary?.pending_kitchen || 0)) === 0;
                              const canClose = summaryPrinted && hasNoOpenOrders;
                              return (
                                <>
                                  <div className="w-full bg-brand-card/30 border border-brand-border/40 rounded-xl p-3 space-y-2 text-xs" dir="rtl">
                                    <span className="text-gray-400 font-semibold block">متطلبات الإغلاق:</span>
                                    <div className={`flex items-center gap-2 ${summaryPrinted ? "text-brand-teal" : "text-gray-500"}`}>
                                      {summaryPrinted ? <CheckCircle2 size={14} /> : <Circle size={14} />}
                                      <span>طباعة ملخص الوردية</span>
                                    </div>
                                    <div className={`flex items-center gap-2 ${hasNoOpenOrders ? "text-brand-teal" : "text-yellow-500"}`}>
                                      {hasNoOpenOrders ? <CheckCircle2 size={14} /> : <Circle size={14} />}
                                      <span>تسوية جميع الطلبات المفتوحة</span>
                                    </div>
                                  </div>
                                  {/* Only manager/admin can close shift */}
                                  <button
                                    onClick={handleCloseShiftClick}
                                    disabled={loading || !canClose}
                                    title={!canClose ? "يجب استيفاء جميع متطلبات الإغلاق" : ""}
                                    className="py-3 px-5 bg-red-600 hover:bg-red-700 text-white font-bold rounded-xl flex items-center gap-1.5 active:translate-y-0.5 btn-hover-active disabled:opacity-50 disabled:cursor-not-allowed"
                                  >
                                    {loading ? <Loader2 size={18} className="animate-spin" /> : <Power size={18} />}
                                    إغلاق الوردية
                                  </button>
                                </>
                              );
                            })()}
                          </div>
                        </div>
                      ) : (
                        /* Cashier: totals are revealed only to the manager at shift change. */
                        <div className="col-span-2 bg-brand-card/30 p-4 rounded-xl border border-brand-border/30 text-center">
                          <span className="text-gray-400 text-xs">
                            إجمالي المبيعات والنقد بيتسلّم للمدير وقت تغيير الوردية.
                          </span>
                        </div>
                      )}
                    </div>
                  )}
                </>
              ) : (
                <div className="text-center py-12 bg-brand-card/20 rounded-3xl border border-brand-border/30 flex flex-col items-center justify-center">
                  <Power size={48} className="text-red-500/80 mb-3" />
                  <h4 className="text-lg font-bold text-white mb-2">لا توجد وردية مفتوحة حالياً</h4>
                  {lastDay && !lastDay.is_active ? (
                    <p className="text-gray-400 text-sm max-w-sm mb-2">
                      يوم العمل مقفول (اتقفل الساعة {String(lastDay.closed_at || "").slice(11, 16)}).
                      المدير يفتح يوم عمل جديد من هنا، وكل الأوردرات والورديات القديمة محفوظة في شاشة الورديات.
                    </p>
                  ) : (
                    <p className="text-gray-400 text-sm max-w-sm mb-6">
                      الوردية مغلقة. يرجى فتح وردية جديدة حتى تتمكن من بدء المعاملات وطباعة الفواتير.
                    </p>
                  )}
                  {openingControls}
                </div>
              )}
            </div>

            {/* Left Panel: Expenses Logging & History (2 cols) */}
            <div className="md:col-span-2 border-r md:border-r border-brand-border/50 pr-0 md:pr-6 space-y-6">
              {activeShift && !showTransfer && (
                <>
                  {/* Expense Form */}
                  <form onSubmit={handleAddExpense} className="space-y-4">
                    <h4 className="text-sm font-bold text-brand-red flex items-center gap-1">
                      <Plus size={16} />
                      تسجيل مصروفات خارجة (نثريات)
                    </h4>
                    <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,1.4fr)] gap-3 items-end">
                      <div className="min-w-0">
                        <label className="text-gray-400 text-xs block mb-1">المبلغ (ج.م)</label>
                        <input
                          type="number"
                          required
                          min="0.01"
                          step="0.01"
                          placeholder="0.00"
                          value={expAmount}
                          onChange={(e) => setExpAmount(e.target.value)}
                          className="w-full h-10 box-border bg-brand-card border border-brand-border/50 rounded-lg px-3 text-white focus:outline-none focus:border-brand-red text-center font-mono font-bold text-sm"
                        />
                      </div>
                      <div className="min-w-0">
                        <label className="text-gray-400 text-xs block mb-1">البند</label>
                        <select
                          value={expCat}
                          onChange={(e) => setExpCat(e.target.value)}
                          className="w-full h-10 box-border bg-brand-card border border-brand-border/50 rounded-lg px-3 text-white text-sm focus:outline-none focus:border-brand-red"
                        >
                          <option value="supplies">مستلزمات وخامات</option>
                          <option value="delivery_fees">رسوم توصيل</option>
                          <option value="other">مصروفات عامة</option>
                        </select>
                      </div>
                      <div className="col-span-2">
                        <label className="text-gray-400 text-xs block mb-1">الوصف التفصيلي</label>
                        <input
                          type="text"
                          required
                          placeholder="مثال: شراء كراتين كول سلو..."
                          value={expDesc}
                          onChange={(e) => setExpDesc(e.target.value)}
                          className="w-full h-10 box-border bg-brand-card border border-brand-border/50 rounded-lg px-3 text-white text-sm focus:outline-none focus:border-brand-red"
                        />
                      </div>
                    </div>
                    <button
                      type="submit"
                      className="w-full py-2 bg-brand-card hover:bg-brand-border/40 text-brand-red border border-brand-red/30 hover:border-brand-red rounded-lg font-semibold text-sm active:translate-y-0.5 btn-hover-active"
                    >
                      تسجيل وحفظ المصروف
                    </button>
                  </form>

                  {/* Expenses history list */}
                  <div className="space-y-2">
                    <h5 className="text-xs font-semibold text-gray-400">سجل المصروفات بالوردية الحالية:</h5>
                    <div className="max-h-48 overflow-y-auto space-y-1.5 pr-1">
                      {expenses.length > 0 ? (
                        expenses.map((exp) => (
                          <div key={exp.id} className="p-2 bg-brand-card/30 border border-brand-border/20 rounded-lg flex justify-between items-center text-xs">
                            <div>
                              <span className="text-white font-medium block">{exp.description}</span>
                              <span className="text-gray-500 mt-0.5 inline-block">
                                {CATEGORY_LABELS[exp.category] || exp.category}
                              </span>
                            </div>
                            <span className="font-bold text-red-400">-{exp.amount} ج.م</span>
                          </div>
                        ))
                      ) : (
                        <p className="text-gray-500 text-xs italic py-2 text-center">لا توجد مصروفات مسجلة.</p>
                      )}
                    </div>
                  </div>
                </>
              )}
            </div>

          </div>
        </div>
      </div>

      <CloseSessionDialog
        isOpen={showCloseDrawer}
        session={cashSession}
        onClose={() => setShowCloseDrawer(false)}
        onSuccess={() => { onShiftStatusChange(); fetchShiftData(); }}
      />

      {/* PIN gate for close shift — always requires manager PIN per backend */}
      <PinDialog
        isOpen={showPinGate}
        onClose={() => setShowPinGate(false)}
        onSuccess={(_managerUser, rawPin) => {
          setShowPinGate(false);
          performCloseShift(rawPin);
        }}
        title="أدخل رمز PIN للمدير لإغلاق الوردية"
      />

      {/* PIN gate for shift transfer — manager authorises the handover */}
      <PinDialog
        isOpen={showTransferPin}
        onClose={() => setShowTransferPin(false)}
        onSuccess={(_managerUser, rawPin) => openTransferWithPin(rawPin)}
        title="أدخل رمز PIN للمدير لنقل الوردية"
      />

      {/* PIN gate for expense entry — only shown when current user is cashier */}
      <PinDialog
        isOpen={showExpensePin}
        onClose={() => { setShowExpensePin(false); setPendingExpense(null); }}
        onSuccess={handleExpensePinConfirmed}
        title="أدخل رمز PIN للمدير لتسجيل المصروف"
      />
    </>
  );
};
