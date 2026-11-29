import React, { useState, useEffect } from "react";
import { 
  ShoppingBag, Search, Tag, CreditCard, RotateCcw,
  Plus, Minus, Trash2, AlertCircle, Archive, X, Save, Pencil
} from "lucide-react";
import { bridge } from "../bridge";
import { useConfirm } from "../components/ConfirmDialog";
import { DiscountDialog } from "../components/DiscountDialog";
import { PaymentDialog } from "../components/PaymentDialog";
import { CustomerLookup } from "../components/CustomerLookup";
import { ManagerApprovalDialog } from "../components/ManagerApprovalDialog";
import { TableGrid } from "../components/TableGrid";

interface POSViewProps {
  currentUser: any;
  // CHANGED: a pickup order sent from the tracking view for handover ("تسليم").
  // When set, POS opens the payment dialog for it. Parent clears it afterwards.
  handoverOrder?: any | null;
  onHandoverConsumed?: () => void;
  // CHANGED: true while the POS tab is visible — used to refresh categories/
  // products when the cashier returns from the products-management screen.
  isActive?: boolean;
}

// Batch 7 (item 15): delivery is the shop's most used order type, so every
// fresh order (app start, entering POS, after confirming) starts as delivery.
const DEFAULT_ORDER_TYPE = "delivery";

export const POSView: React.FC<POSViewProps> = ({ currentUser, handoverOrder, onHandoverConsumed, isActive }) => {
  const { confirm: showConfirm, ConfirmUI } = useConfirm();

  // POS States
  const [categories, setCategories] = useState<any[]>([]);
  const [selectedCatId, setSelectedCatId] = useState<number | null>(null);
  const [products, setProducts] = useState<any[]>([]);
  const [searchQuery, setSearchQuery] = useState("");
  const searchInputRef = React.useRef<HTMLInputElement | null>(null);
  
  const [currentOrder, setCurrentOrder] = useState<any>(null);
  const [parkedCount, setParkedCount] = useState(0);
  const [parkedOrders, setParkedOrders] = useState<any[]>([]);
  const [selectedTable, setSelectedTable] = useState<number | null>(null);
  const [pendingOrderId, setPendingOrderId] = useState<number | null>(null);
  const [pendingTotal, setPendingTotal] = useState(0); // captured before confirm clears cart
  const [pendingOrderType, setPendingOrderType] = useState<string | null>(null); // type of the order being paid
  const [isAmending, setIsAmending] = useState(false); // true when editing existing order
  // B-02: delivery payment mode — 'cash' = driver collects, 'online' = pre-paid
  const [deliveryPaymentMode, setDeliveryPaymentMode] = useState<"cash" | "online">("cash");

  // Dialog Toggles
  const [isDiscountOpen, setIsDiscountOpen] = useState(false);
  const [isPaymentOpen, setIsPaymentOpen] = useState(false);
  const [isCustomerLookupOpen, setIsCustomerLookupOpen] = useState(false);
  const [isTableGridOpen, setIsTableGridOpen] = useState(false);
  const [isParkedPanelOpen, setIsParkedPanelOpen] = useState(false);
  // Manager approval (PIN + reason) for removing items from a SAVED order.
  // Kept for the whole amendment so the cashier is asked once, then passed
  // to save_amendment. The cashier stays logged in.
  const [showAmendApproval, setShowAmendApproval] = useState(false);
  const amendApprovalRef = React.useRef<{ pin: string; reason: string } | null>(null);
  const pendingAmendActionRef = React.useRef<((pin: string, reason: string) => Promise<string | void>) | null>(null);

  // CHANGED: per-item comment editor — which line is being edited + its draft text.
  const [commentIdx, setCommentIdx] = useState<number | null>(null);
  const [commentDraft, setCommentDraft] = useState("");

  // Table occupancy state (table_no -> invoice label)
  const [tableCount, setTableCount] = useState(12);
  const [occupiedTables, setOccupiedTables] = useState<Record<number, string>>({});

  // Load Categories on init
  useEffect(() => {
    fetchCategories();
    fetchCurrentOrder();
    fetchParkedCount();
    fetchTableState();

    // Subscribe to backend changes
    const handleOrderChange = (order: any) => {
      setCurrentOrder(order);
      // If the order has an invoice_no it was loaded from DB (amending mode)
      if (order?.invoice_no) {
        setIsAmending(true);
        if (order.table_no) setSelectedTable(order.table_no);
      } else {
        // Fresh/new order — clear amending flag
        setIsAmending(false);
        amendApprovalRef.current = null;
      }
    };
    const handleParkedChange = (parkedList: any[]) => {
      setParkedCount(parkedList?.length || 0);
    };
    const handleTableStateChange = (state: Record<string, string>) => {
      const parsed: Record<number, string> = {};
      Object.entries(state || {}).forEach(([k, v]) => {
        parsed[parseInt(k)] = v;
      });
      setOccupiedTables(parsed);
    };

    bridge.subscribe("orderChanged", handleOrderChange);
    bridge.subscribe("parkedChanged", handleParkedChange);
    bridge.subscribe("tableStateChanged", handleTableStateChange);

    return () => {
      bridge.unsubscribe("orderChanged", handleOrderChange);
      bridge.unsubscribe("parkedChanged", handleParkedChange);
      bridge.unsubscribe("tableStateChanged", handleTableStateChange);
    };
  }, []);

  // Occupancy may have changed since the last look (other orders, payments)
  useEffect(() => {
    if (isTableGridOpen) {
      fetchTableState();
      // Batch 7 (items 3/4): the table count is an admin setting; the picker
      // and the backend validation read the same value.
      bridge.call<{ table_count: number }>("get_app_settings")
        .then((r) => { if (r?.table_count > 0) setTableCount(r.table_count); })
        .catch(() => {});
    }
  }, [isTableGridOpen]);

  // Fetch products when category changes
  useEffect(() => {
    if (selectedCatId !== null) {
      fetchProducts(selectedCatId);
    }
  }, [selectedCatId]);

  // CHANGED: when the POS tab becomes active, refresh categories + products so
  // a category/item just added in "إدارة المنتجات" shows up without a restart.
  useEffect(() => {
    if (isActive) {
      // Batch 7 (item 15): entering the POS screen starts on delivery, unless
      // an order is in progress (items in the cart, or an amendment).
      bridge.call("get_current_order").then((o: any) => {
        if (o && o.order_type !== DEFAULT_ORDER_TYPE && !o.id && !(o.items?.length > 0)) {
          setSelectedTable(null);
          bridge.call("new_order", { order_type: DEFAULT_ORDER_TYPE }).catch(() => {});
        }
      }).catch(() => {});
      fetchCategories();
      if (selectedCatId !== null) fetchProducts(selectedCatId);
    }
  }, [isActive]);

  // CHANGED: handover ("تسليم") from the tracking view — the pickup order was
  // already loaded by the parent via load_order, so just open the payment
  // dialog for it. pendingOrderType stays null-of-takeaway → finalize=true, so
  // paying closes the order (same path as the old immediate-pay pickup flow).
  useEffect(() => {
    if (!handoverOrder) return;
    setPendingOrderId(handoverOrder.id);
    setPendingTotal(handoverOrder.total || 0);
    setPendingOrderType(handoverOrder.order_type || "pickup");
    setIsPaymentOpen(true);
    onHandoverConsumed?.();
  }, [handoverOrder]);

  const fetchCategories = async () => {
    try {
      const res = await bridge.call("get_active_categories");
      setCategories(res || []);
      if (res && res.length > 0) {
        // CHANGED: keep the current category selected on refresh if it still
        // exists (so returning to POS doesn't jump back to the first tab);
        // only fall back to the first category when none is selected.
        setSelectedCatId((prev) =>
          prev != null && res.some((c: any) => c.id === prev) ? prev : res[0].id
        );
      }
    } catch (e) {
      console.error(e);
    }
  };

  const fetchProducts = async (catId: number) => {
    try {
      const res = await bridge.call("get_products_by_category", { category_id: catId });
      setProducts(res || []);
    } catch (e) {
      console.error(e);
    }
  };

  const fetchCurrentOrder = async () => {
    try {
      let res = await bridge.call("get_current_order");
      if (!res) {
        // Batch 7 (item 15): a fresh order starts as delivery, the shop's most used type
        res = await bridge.call("new_order", { order_type: DEFAULT_ORDER_TYPE });
      }
      setCurrentOrder(res);
    } catch (e) {
      console.error(e);
    }
  };

  const fetchParkedCount = async () => {
    try {
      const res = await bridge.call("get_parked_orders");
      setParkedCount(res?.length || 0);
    } catch (e) {
      console.error(e);
    }
  };

  const fetchTableState = async () => {
    try {
      const state = await bridge.call("get_table_state");
      if (state && typeof state === "object") {
        const parsed: Record<number, string> = {};
        Object.entries(state).forEach(([k, v]) => {
          parsed[parseInt(k)] = v as string;
        });
        setOccupiedTables(parsed);
      }
    } catch (e) {
      console.error(e);
    }
  };

  const handleProductSearch = async (query: string) => {
    setSearchQuery(query);
    if (!query) {
      if (selectedCatId !== null) fetchProducts(selectedCatId);
      return;
    }
    try {
      const res = await bridge.call("search_products", { query });
      setProducts(res || []);
    } catch (e) {
      console.error(e);
    }
  };

  const handleAddProduct = async (prod: any) => {
    try {
      await bridge.call("add_item", {
        product_id: prod.id,
        product_name: prod.name,
        quantity: 1,
        unit_price: prod.price,
        notes: ""
      });
    } catch (e: any) {
      alert("فشل إضافة المنتج: " + e.message);
    }
  };

  const handleQtyChange = async (idx: number, delta: number) => {
    try {
      await bridge.call("change_item_quantity", { index: idx, delta });
    } catch (e: any) {
      alert(e.message);
    }
  };

  // CHANGED: per-item comment (ملاحظة). Open the inline editor prefilled with the
  // item's current note; save persists it via set_item_note.
  const handleOpenComment = (idx: number, currentNote: string) => {
    setCommentIdx(idx);
    setCommentDraft(currentNote || "");
  };

  // A half-typed note must never follow the cashier to the next order.
  useEffect(() => {
    setCommentIdx(null);
    setCommentDraft("");
  }, [currentOrder?.id]);

  const handleSaveComment = async (idx: number) => {
    try {
      await bridge.call("set_item_note", { index: idx, note: commentDraft.trim() });
      setCommentIdx(null);
      setCommentDraft("");
    } catch (e: any) {
      alert(e.message);
    }
  };

  // Ask a manager (PIN + reason) before the next step, without logging the
  // cashier out. The approval is kept for the rest of this amendment.
  const requestAmendApproval = (action: (pin: string, reason: string) => Promise<string | void>) => {
    pendingAmendActionRef.current = action;
    setShowAmendApproval(true);
  };

  const handleDeleteItemClick = (idx: number) => {
    // Batch 7 (item 12): manager approval only for items already SAVED (sent
    // to the kitchen: the item has a DB id). Items still in the unsent cart,
    // or added during an amendment, are removed freely by anyone.
    const item = currentOrder?.items?.[idx];
    if (currentOrder?.id && item?.id) {
      // Saved item: removal always needs a manager PIN + a reason (who/why is
      // recorded), even when the logged-in user is a manager.
      const existing = amendApprovalRef.current;
      if (existing) {
        performDeleteItem(idx, existing.pin);
      } else {
        requestAmendApproval(async (pin, reason) => {
          try {
            await bridge.call("remove_item", { index: idx, manager_pin: pin });
          } catch (e: any) {
            return e.message as string;
          }
          amendApprovalRef.current = { pin, reason };
        });
      }
      return;
    }
    performDeleteItem(idx);
  };

  const performDeleteItem = async (idx: number, managerPin?: string) => {
    try {
      await bridge.call("remove_item", { index: idx, ...(managerPin ? { manager_pin: managerPin } : {}) });
    } catch (e: any) {
      alert(e.message);
    }
  };

  const handleSetOrderType = async (type: string) => {
    try {
      // Guard: if items already exist, confirm before switching (clears cart)
      if (currentOrder && currentOrder.items.length > 0) {
        const choice = await showConfirm(
          "تحويل نوع الطلب سيمسح العناصر الحالية. هل تريد المتابعة؟"
        );
        if (!choice) return;
      }

      // CHANGED: open the table picker instantly for dine-in, BEFORE the
      // new_order backend round-trip, so pressing "صالة" shows it immediately
      // instead of only after the async call (or after touching the table box).
      if (type === "dine_in") {
        setSelectedTable(null);
        setIsTableGridOpen(true);
      }

      await bridge.call("new_order", { order_type: type });
      setSelectedTable(null);
      setIsAmending(false);
      // B-02: reset delivery payment mode whenever order type changes
      setDeliveryPaymentMode("cash");
      // Delivery/pickup: add items first, customer info prompted at checkout
    } catch (e: any) {
      // Roll back the optimistic picker if the order could not be created
      if (type === "dine_in") setIsTableGridOpen(false);
      alert(e.message);
    }
  };


  const handleTableSelect = async (tableNo: number) => {
    if (tableNo === selectedTable) return;
    try {
      // Amending a saved order: move it to the new table (persisted).
      // change_table rejects tables already held by another open order.
      if (isAmending && currentOrder?.id) {
        await bridge.call("change_table", { table_number: tableNo });
        setSelectedTable(tableNo);
        setIsTableGridOpen(false);
        await fetchCurrentOrder();
        fetchTableState();
        return;
      }
      // Occupied table: open its order so the cashier can add to it
      if (tableNo in occupiedTables) {
        if (
          currentOrder?.items?.length > 0 &&
          !(await showConfirm("فتح طلب هذه الطاولة سيمسح العناصر الحالية. هل تريد المتابعة؟"))
        ) return;
        await bridge.call("load_order_by_table", { table_number: tableNo });
        setSelectedTable(tableNo);
        setIsTableGridOpen(false);
        await fetchCurrentOrder();
        fetchTableState();
        return;
      }
      // Free table: stays open so the selection is visible until confirmed
      await bridge.call("set_table", { table_number: tableNo });
      setSelectedTable(tableNo);
    } catch (e: any) {
      alert("فشل تعيين الطاولة: " + e.message);
    }
  };

  const handleCustomerSelect = async (customer: any, address: any) => {
    try {
      const isPickup = currentOrder?.order_type === "pickup";
      await bridge.call("set_customer_info", {
        customer_id: customer.id,
        name: customer.name,
        phone: customer.phone,
        address: isPickup ? "استلام محل" : address.street_name,
        // H19: the backend resolves zone/delivery_fee from address_id —
        // these are display-only fallbacks, never trusted for the charge.
        zone: isPickup ? "" : address.zone_name,
        delivery_fee: isPickup ? 0 : address.delivery_fee,
        address_id: isPickup ? undefined : address.id,
        // B-02: include the selected payment mode for delivery orders
        payment_method: currentOrder?.order_type === "delivery" ? deliveryPaymentMode : undefined,
      });
      setIsCustomerLookupOpen(false);
    } catch (e: any) {
      alert(e.message);
    }
  };

  const handleApplyDiscount = async (type: "flat" | "percent", amount: number, managerPin?: string): Promise<void> => {
    if (!currentOrder) return;
    // Throws on failure — callers are responsible for displaying the error.
    await bridge.call("apply_discount", {
      value: amount,
      discount_type: type,
      ...(managerPin ? { manager_pin: managerPin } : {}),
    });
  };

  const handleParkOrder = async () => {
    if (!currentOrder || currentOrder.items.length === 0) return;
    try {
      await bridge.call("park_order");
    } catch (e: any) {
      alert(e.message);
    }
  };

  const handleCheckoutClick = async () => {
    if (!currentOrder || currentOrder.items.length === 0) return;

    // Validation: delivery and pickup both need a customer phone
    if ((currentOrder.order_type === "delivery" || currentOrder.order_type === "pickup") && !currentOrder.customer_phone) {
      alert("يرجى اختيار عميل لهذا الطلب");
      setIsCustomerLookupOpen(true);
      return;
    }

    // Validation: dine-in needs a table
    if (currentOrder.order_type === "dine_in" && !selectedTable) {
      alert("يرجى اختيار رقم الطاولة أولاً");
      setIsTableGridOpen(true);
      return;
    }

    // ── Amending mode: save changes to existing order ──────────────────
    // Saving an amendment only confirms the added/removed items — it must NOT
    // collect payment again (that would re-charge the full total of an order
    // that is still open). Payment stays a separate step, so this behaves the
    // same for every order type.
    if (isAmending) {
      const finishAmendment = async (amendRes: { print_failed?: boolean } | undefined) => {
        amendApprovalRef.current = null;
        setIsAmending(false);
        setSelectedTable(null);
        // CHANGED: start a fresh empty order instead of re-fetching the just-saved
        // one. fetchCurrentOrder() would reload the saved order (with invoice_no),
        // keeping its items in the cart and staying in amending mode. new_order
        // resets the workspace so the cashier sees a clean "new order".
        await bridge.call("new_order", { order_type: DEFAULT_ORDER_TYPE });
        await fetchCurrentOrder();
        fetchParkedCount();
        fetchTableState();
        alert("تم حفظ تعديلات الطلب بنجاح!");
        if (amendRes?.print_failed) {
          alert("تعذّرت طباعة تذكرة التعديل — يرجى إبلاغ المدير");
        }
      };
      try {
        const approval = amendApprovalRef.current;
        const amendRes = await bridge.call<{ print_failed?: boolean }>(
          "save_amendment",
          approval ? { manager_pin: approval.pin, reason: approval.reason } : {}
        );
        await finishAmendment(amendRes);
      } catch (e: any) {
        if (e?.code === "manager_pin_required" || e?.code === "removal_reason_required") {
          // Items were removed or reduced on a saved order: a manager must
          // approve with their PIN and give a reason. Cashier stays logged in.
          requestAmendApproval(async (pin, reason) => {
            try {
              const amendRes = await bridge.call<{ print_failed?: boolean }>(
                "save_amendment", { manager_pin: pin, reason }
              );
              await finishAmendment(amendRes);
            } catch (err: any) {
              return err.message as string;
            }
          });
        } else {
          alert("فشل حفظ التعديلات: " + e.message);
        }
      }
      return;
    }

    // ── Normal mode: confirm new order ────────────────────────────────
    try {
      // Capture total + type NOW before confirm_order resets the order state
      const capturedTotal = currentOrder?.total || 0;
      const capturedType = currentOrder?.order_type || null;

      // Step 1: confirm_order — validates, saves to DB, prints kitchen ticket
      const confirmRes = await bridge.call<{
        invoice_no: string;
        needs_immediate_payment: boolean;
        order_id: number;
        print_failed?: boolean;
      }>("confirm_order");

      if (confirmRes.print_failed) {
        alert("تعذّرت طباعة تذكرة المطبخ — يرجى إبلاغ المدير");
      }

      if (confirmRes.needs_immediate_payment) {
        // Step 2A: Takeaway/pickup — show PaymentDialog to collect payment
        setPendingOrderId(confirmRes.order_id);
        setPendingTotal(capturedTotal); // use captured total, not current (cleared) order
        setPendingOrderType(capturedType);
        setIsPaymentOpen(true);
      } else {
        // Step 2B: Delivery — no immediate payment (driver collects)
        // Clear workspace and start fresh
        setSelectedTable(null);
        await fetchCurrentOrder();
        fetchParkedCount();
        // Delivery orders: the user already pressed confirm, no second notice.
        if (capturedType !== "delivery") {
          alert(`تم تأكيد الطلب بنجاح! رقم الفاتورة: ${confirmRes.invoice_no}`);
        }
      }
    } catch (e: any) {
      alert("فشل تأكيد الطلب: " + e.message);
    }
  };

  // Settle an open dine-in table: pay the full order total and close it.
  // The order is already saved, so this just collects payment (no re-confirm).
  const handleCashOut = () => {
    if (!currentOrder?.id || !currentOrder.items?.length) return;
    setPendingOrderId(currentOrder.id);
    setPendingTotal(currentOrder.total || 0);
    setPendingOrderType(currentOrder.order_type || null);
    setIsPaymentOpen(true);
  };

  const handlePaymentConfirm = async (paymentMethod: string, amountPaid: number, _change: number, tipAmount: number) => {
    if (!pendingOrderId) return;
    // Takeaway is paid now but stays on the live board until it is picked up
    // (auto-closed after its window). Other types close immediately.
    const keepOpen = pendingOrderType === "takeaway";
    try {
      // complete_payment — records payment, prints customer receipt
      const payRes = await bridge.call<{ print_failed?: boolean }>("complete_payment", {
        order_id: pendingOrderId,
        payment_method: paymentMethod,
        amount_paid: amountPaid,
        keep_open: keepOpen,
        tip_amount: tipAmount,
      });

      setIsPaymentOpen(false);
      setPendingOrderId(null);
      setPendingOrderType(null);
      setIsAmending(false);
      setSelectedTable(null);

      // Clear workspace and start fresh
      await fetchCurrentOrder();
      fetchParkedCount();

      alert(keepOpen
        ? "تم تسجيل الدفع — الطلب في قائمة الانتظار حتى الاستلام"
        : "تم تأكيد الطلب وتسجيل الدفع بنجاح!");

      if (payRes?.print_failed) {
        alert("تعذّرت طباعة الفاتورة — يرجى إبلاغ المدير");
      }
    } catch (e: any) {
      // L4: a double-tap on Pay sends this same request twice. The first tap
      // already paid and completed the order — by the time the second tap's
      // response arrives, the backend correctly refuses to process it again,
      // but that refusal is not itself a problem: nothing went wrong, the
      // order is paid. Showing it as a plain error ("فشل تسجيل الدفع") would
      // tell the cashier the opposite of what happened.
      if (String(e.message || "").includes("الطلب مكتمل بالفعل")) {
        setIsPaymentOpen(false);
        setPendingOrderId(null);
        setPendingOrderType(null);
        setIsAmending(false);
        setSelectedTable(null);
        await fetchCurrentOrder();
        fetchParkedCount();
        alert("الطلب مدفوع ومؤكد بالفعل");
        return;
      }
      alert("فشل تسجيل الدفع: " + e.message);
    }
  };

  const handlePaymentConfirmSplit = async (parts: { method: string; amount: number }[], cashReceived: number) => {
    if (!pendingOrderId) return;
    const keepOpen = pendingOrderType === "takeaway";
    try {
      const payRes = await bridge.call<{ print_failed?: boolean }>("complete_payment_split", {
        order_id: pendingOrderId,
        parts,
        cash_received: cashReceived,
        keep_open: keepOpen,
      });
      setIsPaymentOpen(false);
      setPendingOrderId(null);
      setPendingOrderType(null);
      setIsAmending(false);
      setSelectedTable(null);
      await fetchCurrentOrder();
      fetchParkedCount();
      alert(keepOpen
        ? "تم تسجيل الدفع — الطلب في قائمة الانتظار حتى الاستلام"
        : "تم تأكيد الطلب وتسجيل الدفع بنجاح!");
      if (payRes?.print_failed) {
        alert("تعذّرت طباعة الفاتورة — يرجى إبلاغ المدير");
      }
    } catch (e: any) {
      alert("فشل تسجيل الدفع: " + e.message);
    }
  };

  // Parked orders panel
  const handleOpenParkedPanel = async () => {
    try {
      const res = await bridge.call("get_parked_orders");
      setParkedOrders(res || []);
      setIsParkedPanelOpen(true);
    } catch (e: any) {
      alert(e.message);
    }
  };

  const handleResumeParked = async (index: number) => {
    try {
      const restored = await bridge.call<any>("resume_parked_order", { index });
      setIsParkedPanelOpen(false);
      const order = restored || await bridge.call<any>("get_current_order");
      setSelectedTable(order?.table_no ?? null);
      await fetchCurrentOrder();
      fetchParkedCount();
    } catch (e: any) {
      alert("فشل استرجاع الطلب: " + e.message);
    }
  };

  const handleClearOrder = async () => {
    if (!(await showConfirm("هل أنت متأكد من رغبتك في مسح الطلب الحالي بالكامل؟"))) return;
    try {
      await bridge.call("new_order", { order_type: currentOrder?.order_type || "dine_in" });
    } catch (e: any) {
      console.error(e);
    }
  };

  // Cashier keyboard shortcuts (POS tab only, never while a dialog is open):
  //   "/" or F2  focus the quick menu search
  //   Enter      (in search) add the first match, clear and refocus the search
  //   Esc        (in search) clear the search
  //   F8         open the discount dialog
  //   F9         checkout
  const anyDialogOpen =
    isDiscountOpen || isPaymentOpen || isCustomerLookupOpen || isTableGridOpen ||
    isParkedPanelOpen || showAmendApproval || commentIdx !== null;
  useEffect(() => {
    if (!isActive) return;
    const onKey = (e: KeyboardEvent) => {
      if (anyDialogOpen || e.ctrlKey || e.metaKey || e.altKey) return;
      const target = e.target as HTMLElement | null;
      const typing = !!target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable);
      if (e.key === "F2" || (e.key === "/" && !typing)) {
        e.preventDefault();
        searchInputRef.current?.focus();
        searchInputRef.current?.select();
      } else if (e.key === "F9") {
        e.preventDefault();
        handleCheckoutClick();
      } else if (e.key === "F8") {
        e.preventDefault();
        if (currentOrder && currentOrder.items.length > 0 && !currentOrder.is_paid) setIsDiscountOpen(true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  return (
    <>
    {/* Batch 7 (item 1): always side by side (cart narrower on small windows), never
        stacked, so a half-width window cannot push the cart bar over the product cards.
        flex-1/min-h-0 fills the main area exactly (the old 100vh-64px was taller than it). */}
    <div className="flex-1 min-h-0 flex flex-row overflow-hidden">
      
      {/* Right Column: Order Cart Workspace (40% width) */}
      <div className="w-[300px] min-[640px]:w-[360px] lg:w-[420px] shrink-0 bg-brand-surface border-l border-brand-border/60 flex flex-col min-h-0">
        
        {/* Order Type Header */}
        <div className="p-4 bg-brand-card/80 border-b border-brand-border/40 space-y-3 shrink-0">
          {/* Amending indicator */}
          {isAmending && (
            <div className="py-1.5 px-3 bg-yellow-900/20 border border-yellow-700/40 rounded-lg text-xs text-yellow-400 font-bold flex items-center justify-between">
              <span>⚠️ تعديل طلب موجود</span>
              <button
                onClick={() => { amendApprovalRef.current = null; setIsAmending(false); bridge.call("new_order", { order_type: DEFAULT_ORDER_TYPE }); }}
                className="text-[10px] text-gray-400 hover:text-white"
              >
                إلغاء التعديل
              </button>
            </div>
          )}
          <div className="grid grid-cols-4 gap-2">
            {[
              { id: "delivery", name: "دليفري" },
              { id: "takeaway", name: "تيك أواي" },
              { id: "dine_in", name: "صالة" },
              { id: "pickup", name: "استلام محل" }
            ].map((ot) => (
              <button
                key={ot.id}
                type="button"
                onClick={() => handleSetOrderType(ot.id)}
                className={`py-2 px-1 text-xs font-bold rounded-xl border transition-all ${
                  currentOrder?.order_type === ot.id
                    ? "bg-brand-red/10 border-brand-red text-brand-red"
                    : "bg-brand-surface border-brand-border/40 text-gray-400 hover:text-white"
                }`}
              >
                {ot.name}
              </button>
            ))}
          </div>

          {/* Delivery customer info block */}
          {currentOrder?.order_type === "delivery" && (
            <div className="space-y-2">
              {/* Payment mode toggle — B-02 */}
              <div className="flex rounded-xl overflow-hidden border border-brand-border/50 text-xs font-bold">
                <button
                  id="delivery-payment-cash"
                  type="button"
                  onClick={async () => {
                    setDeliveryPaymentMode("cash");
                    if (currentOrder?.customer_phone) {
                      // Re-send with updated payment mode if customer already selected
                      await bridge.call("set_customer_info", {
                        customer_id: currentOrder.customer_id,
                        name: currentOrder.customer_name,
                        phone: currentOrder.customer_phone,
                        address: currentOrder.customer_address,
                        zone: currentOrder.customer_zone,
                        delivery_fee: currentOrder.delivery_fee,
                        payment_method: "cash",
                      });
                    }
                  }}
                  className={`flex-1 py-2 transition-all ${
                    deliveryPaymentMode === "cash"
                      ? "bg-emerald-600 text-white"
                      : "bg-brand-surface text-gray-400 hover:text-white"
                  }`}
                >
                  💵 كاش عند الاستلام
                </button>
                <button
                  id="delivery-payment-online"
                  type="button"
                  onClick={async () => {
                    setDeliveryPaymentMode("online");
                    if (currentOrder?.customer_phone) {
                      await bridge.call("set_customer_info", {
                        customer_id: currentOrder.customer_id,
                        name: currentOrder.customer_name,
                        phone: currentOrder.customer_phone,
                        address: currentOrder.customer_address,
                        zone: currentOrder.customer_zone,
                        delivery_fee: currentOrder.delivery_fee,
                        payment_method: "online",
                      });
                    }
                  }}
                  className={`flex-1 py-2 transition-all ${
                    deliveryPaymentMode === "online"
                      ? "bg-blue-600 text-white"
                      : "bg-brand-surface text-gray-400 hover:text-white"
                  }`}
                >
                  💳 أونلاين (مدفوع مسبقًا)
                </button>
              </div>

              {/* Customer row */}
              <div className="p-3 bg-brand-surface/60 border border-brand-border/50 rounded-xl flex justify-between items-center text-xs">
                {currentOrder.customer_name ? (
                  <div>
                    <span className="text-white font-bold block">{currentOrder.customer_name}</span>
                    <span className="text-gray-400 block mt-1 font-mono">{currentOrder.customer_phone}</span>
                    <span className="text-brand-red mt-1 block">العنوان: {currentOrder.customer_address}</span>
                  </div>
                ) : (
                  <span className="text-gray-400 italic">لم يتم اختيار عميل (مطلوب قبل التأكيد)</span>
                )}
                <button
                  onClick={() => setIsCustomerLookupOpen(true)}
                  className="py-1 px-3 bg-brand-red text-brand-dark hover:bg-opacity-90 font-bold rounded-lg"
                >
                  {currentOrder.customer_name ? "تغيير" : "اختيار عميل"}
                </button>
              </div>
            </div>
          )}

          {/* Pickup customer info block */}
          {currentOrder?.order_type === "pickup" && (
            <div className="p-3 bg-brand-surface/60 border border-brand-border/50 rounded-xl flex justify-between items-center text-xs">
              {currentOrder.customer_name ? (
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-white font-bold block">{currentOrder.customer_name}</span>
                    <span className="py-0.5 px-2 bg-purple-900/40 border border-purple-700/50 text-purple-300 rounded-md text-[10px] font-bold">
                      استلام محل
                    </span>
                  </div>
                  <span className="text-gray-400 block mt-1 font-mono">{currentOrder.customer_phone}</span>
                </div>
              ) : (
                <span className="text-gray-400 italic">لم يتم اختيار عميل (مطلوب قبل التأكيد)</span>
              )}
              <button
                onClick={() => setIsCustomerLookupOpen(true)}
                className="py-1 px-3 bg-brand-red text-brand-dark hover:bg-opacity-90 font-bold rounded-lg"
              >
                {currentOrder.customer_name ? "تغيير" : "اختيار عميل"}
              </button>
            </div>
          )}

          {/* Dine-in table info block */}
          {currentOrder?.order_type === "dine_in" && (
            <div className="p-3 bg-brand-surface/60 border border-brand-border/50 rounded-xl flex justify-between items-center text-xs">
              {selectedTable ? (
                <div className="flex items-center gap-2">
                  <span className="text-gray-400">طاولة رقم:</span>
                  <span className="text-2xl font-black text-brand-red font-mono">{selectedTable}</span>
                </div>
              ) : (
                <span className="text-red-400 italic">لم يتم اختيار طاولة بعد!</span>
              )}
              <button
                onClick={() => setIsTableGridOpen(true)}
                className="py-1 px-3 bg-brand-red text-brand-dark hover:bg-opacity-90 font-bold rounded-lg"
              >
                {selectedTable ? "تغيير الطاولة" : "اختيار طاولة"}
              </button>
            </div>
          )}
        </div>

        {/* Order Item Lines */}
        <div className="flex-1 overflow-y-auto p-4 space-y-3">
          {currentOrder?.items && currentOrder.items.length > 0 ? (
            currentOrder.items.map((item: any, idx: number) => (
              <div
                key={idx}
                className="p-3 bg-brand-card/40 border border-brand-border/30 rounded-xl hover:bg-brand-card/60 transition-all"
              >
                <div className="flex justify-between items-center">
                  {/* Product Name & Qty */}
                  <div className="flex-1">
                    <span className="text-white font-bold text-sm block">{item.product_name}</span>
                    <span className="text-xs text-brand-red font-bold mt-1 inline-block">
                      {item.unit_price} ج.م
                    </span>
                    {item.notes && commentIdx !== idx && (
                      <span className="text-[10px] text-gray-500 block mt-0.5 bg-brand-dark/20 p-1 rounded">
                        ملاحظة: {item.notes}
                      </span>
                    )}
                  </div>

                  {/* Controls */}
                  <div className="flex items-center gap-3">
                    <div className="flex items-center bg-brand-card border border-brand-border/40 rounded-xl p-1">
                      <button
                        onClick={() => handleQtyChange(idx, 1)}
                        className="h-8 w-8 text-white hover:text-brand-red flex items-center justify-center rounded-lg active:scale-95"
                      >
                        <Plus size={16} />
                      </button>
                      <span className="w-8 text-center text-white font-bold font-mono">{item.quantity}</span>
                      <button
                        onClick={() => handleQtyChange(idx, -1)}
                        className="h-8 w-8 text-white hover:text-brand-red flex items-center justify-center rounded-lg active:scale-95"
                      >
                        <Minus size={16} />
                      </button>
                    </div>

                    {/* CHANGED: per-item comment (pen) button */}
                    <button
                      onClick={() => (commentIdx === idx ? setCommentIdx(null) : handleOpenComment(idx, item.notes))}
                      title="إضافة ملاحظة للصنف"
                      className={`h-9 w-9 rounded-xl flex items-center justify-center border transition-all ${
                        item.notes || commentIdx === idx
                          ? "text-brand-red bg-brand-red/10 border-brand-red/40"
                          : "text-gray-400 hover:text-brand-red bg-brand-card border-brand-border/40"
                      }`}
                    >
                      <Pencil size={15} />
                    </button>

                    <button
                      onClick={() => handleDeleteItemClick(idx)}
                      className="h-9 w-9 text-red-400 hover:text-red-300 bg-red-950/20 hover:bg-red-950/50 border border-red-900/30 rounded-xl flex items-center justify-center"
                    >
                      <Trash2 size={16} />
                    </button>
                  </div>
                </div>

                {/* CHANGED: inline comment editor, shown for the item being edited */}
                {commentIdx === idx && (
                  <div className="mt-2 flex items-center gap-2 animate-in slide-in-from-top-1 duration-150">
                    <input
                      type="text"
                      autoFocus
                      value={commentDraft}
                      onChange={(e) => setCommentDraft(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") handleSaveComment(idx);
                        if (e.key === "Escape") { setCommentIdx(null); setCommentDraft(""); }
                      }}
                      onBlur={() => {
                        if (commentDraft.trim() !== (item.notes || "").trim()) handleSaveComment(idx);
                      }}
                      placeholder="ملاحظة للصنف (مثلاً: بدون بصل)..."
                      className="flex-1 bg-brand-dark border border-brand-border/50 rounded-lg py-2 px-3 text-white text-xs placeholder-gray-500 focus:outline-none focus:border-brand-red text-right"
                    />
                    <button
                      onClick={() => handleSaveComment(idx)}
                      className="py-2 px-3 bg-brand-red text-brand-dark hover:bg-opacity-90 rounded-lg text-xs font-bold active:translate-y-0.5"
                    >
                      حفظ
                    </button>
                  </div>
                )}
              </div>
            ))
          ) : (
            <div className="h-full flex flex-col items-center justify-center text-center text-gray-500 space-y-2">
              <ShoppingBag size={48} className="text-brand-border/50" />
              <p className="text-sm">سلة المشتريات فارغة</p>
              <p className="text-xs">اضغط على أي وجبة في اليسار لإضافتها للطلب</p>
            </div>
          )}
        </div>

        {/* Totals Summary */}
        <div className="p-3 bg-brand-card border-t border-brand-border/60 space-y-2.5 shrink-0">
          <div className="space-y-1 text-xs">
            <div className="flex justify-between items-center text-gray-400">
              <span>المجموع الفرعي:</span>
              <span className="font-bold font-mono text-white">{(currentOrder?.subtotal || 0).toFixed(2)} ج.م</span>
            </div>
            {currentOrder?.discount_amount > 0 && (
              <div className="flex justify-between items-center text-red-400">
                <span>الخصم المطبق:</span>
                <span className="font-bold font-mono">-{currentOrder.discount_amount.toFixed(2)} ج.م</span>
              </div>
            )}
            {currentOrder?.delivery_fee > 0 && (
              <div className="flex justify-between items-center text-brand-red">
                <span>خدمة التوصيل (الطيار):</span>
                <span className="font-bold font-mono">+{currentOrder.delivery_fee.toFixed(2)} ج.م</span>
              </div>
            )}
            <div className="h-px bg-brand-border/30" />
            <div className="flex justify-between items-center">
              <span className="text-sm font-bold text-white">الإجمالي الكلي:</span>
              <span className="text-xl font-black text-brand-red font-mono">
                {(currentOrder?.total || 0).toFixed(2)} ج.م
              </span>
            </div>
          </div>

          {/* Action keys */}
          <div className="grid grid-cols-3 gap-2">
            <button
              onClick={handleClearOrder}
              className="py-2 bg-brand-border/20 border border-brand-border/40 hover:bg-brand-border/40 text-gray-300 font-bold rounded-xl text-xs active:translate-y-0.5 btn-hover-active flex items-center justify-center gap-1"
            >
              <RotateCcw size={14} />
              مسح
            </button>
            <button
              onClick={handleParkOrder}
              disabled={!currentOrder || currentOrder.items.length === 0}
              className="py-2 bg-brand-card hover:bg-brand-border/20 text-brand-red border border-brand-red/20 rounded-xl text-xs font-bold active:translate-y-0.5 btn-hover-active flex items-center justify-center gap-1 disabled:opacity-50"
            >
              <Tag size={14} />
              تعليق
            </button>
            <button
              onClick={() => setIsDiscountOpen(true)}
              disabled={!currentOrder || currentOrder.items.length === 0}
              className="py-2 bg-brand-card hover:bg-brand-border/20 text-brand-red border border-brand-red/20 rounded-xl text-xs font-bold active:translate-y-0.5 btn-hover-active flex items-center justify-center gap-1 disabled:opacity-50"
            >
              <Tag size={14} />
              خصم
            </button>
          </div>

          {/* Parked orders retrieval button */}
          {parkedCount > 0 && (
            <button
              onClick={handleOpenParkedPanel}
              className="w-full py-2.5 bg-brand-card hover:bg-brand-border/20 text-brand-red border border-brand-red/30 rounded-xl text-xs font-bold flex items-center justify-center gap-2 transition-all"
            >
              <Archive size={14} />
              استرجاع طلب معلّق ({parkedCount})
            </button>
          )}

          {isAmending && currentOrder?.order_type === "dine_in" ? (
            // Open dine-in table: save added items (no charge) OR settle & close.
            <div className="space-y-2">
              <button
                onClick={handleCheckoutClick}
                disabled={!currentOrder || currentOrder.items.length === 0}
                className="w-full py-3 bg-orange-500 hover:bg-orange-400 text-brand-dark disabled:opacity-50 font-black text-base rounded-xl flex items-center justify-center gap-2 shadow-lg active:translate-y-0.5 btn-hover-active transition-colors"
              >
                <Save size={20} />
                حفظ التعديلات
              </button>
              <button
                onClick={handleCashOut}
                disabled={!currentOrder || currentOrder.items.length === 0}
                className="w-full py-3 bg-brand-red hover:bg-opacity-95 text-brand-dark disabled:opacity-50 font-black text-base rounded-xl flex items-center justify-center gap-2 shadow-lg active:translate-y-0.5 btn-hover-active transition-colors"
              >
                <CreditCard size={20} />
                دفع وإغلاق الفاتورة
              </button>
            </div>
          ) : (
            <button
              onClick={handleCheckoutClick}
              disabled={!currentOrder || currentOrder.items.length === 0}
              className={`w-full py-3 ${isAmending ? "bg-orange-500 hover:bg-orange-400" : "bg-brand-red hover:bg-opacity-95"} text-brand-dark disabled:opacity-50 font-black text-base rounded-xl flex items-center justify-center gap-2 shadow-lg active:translate-y-0.5 btn-hover-active transition-colors`}
            >
              <CreditCard size={20} />
              {isAmending
                ? "حفظ التعديلات"
                : (currentOrder?.order_type === "dine_in" ||
                   currentOrder?.order_type === "pickup")
                /* CHANGED: pickup confirms only (pays later on handover) */
                ? "تأكيد الطلب"
                : "تأكيد ودفع الفاتورة"}
            </button>
          )}
        </div>

      </div>

      {/* Left Column: Product Selection Area (60% width) */}
      <div className="flex-1 min-w-0 min-h-0 flex flex-col bg-brand-dark">
        
        {/* Category horizontal bar & search */}
        <div className="p-4 bg-brand-card/30 border-b border-brand-border/40 flex flex-col md:flex-row gap-4 items-center justify-between">
          
          {/* Search bar */}
          <div className="relative w-full md:w-72">
            <input
              type="text"
              ref={searchInputRef}
              placeholder="ابحث عن وجبة أو مشروب...  ( / أو F2 )"
              value={searchQuery}
              onChange={(e) => handleProductSearch(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && products.length > 0 && searchQuery) {
                  e.preventDefault();
                  handleAddProduct(products[0]);
                  handleProductSearch("");
                  searchInputRef.current?.focus();
                } else if (e.key === "Escape") {
                  handleProductSearch("");
                  searchInputRef.current?.blur();
                }
              }}
              className="w-full bg-brand-card border border-brand-border/60 rounded-xl py-2 px-4 text-sm text-white placeholder-gray-500 focus:outline-none focus:border-brand-red text-right"
            />
            <Search className="absolute left-3 top-2.5 text-gray-500" size={16} />
          </div>

          {/* Category Tabs */}
          <div className="flex gap-2 overflow-x-auto w-full md:w-auto pb-1 md:pb-0 pr-1">
            {categories.map((cat) => (
              <button
                key={cat.id}
                type="button"
                onClick={() => {
                  setSelectedCatId(cat.id);
                  setSearchQuery("");
                }}
                className={`py-2 px-4 text-xs font-bold rounded-full border whitespace-nowrap transition-all ${
                  selectedCatId === cat.id && !searchQuery
                    ? "bg-brand-red text-brand-dark border-brand-red"
                    : "bg-brand-card border-brand-border/40 text-gray-400 hover:text-white"
                }`}
              >
                {cat.name}
              </button>
            ))}
          </div>
        </div>

        {/* Product Cards Grid */}
        <div className="flex-1 overflow-y-auto p-6">
          {products.length > 0 ? (
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-4">
              {products.map((prod) => (
                <div
                  key={prod.id}
                  onClick={() => handleAddProduct(prod)}
                  className="p-4 bg-brand-card hover:bg-brand-border/10 border border-brand-border/40 rounded-2xl cursor-pointer flex flex-col justify-between min-h-40 min-w-0 gap-4 transition-all hover:scale-[1.03] active:scale-[0.97] group"
                >
                  <div>
                    <h4 className="text-white font-bold text-sm leading-snug break-words [overflow-wrap:anywhere] group-hover:text-brand-red transition-colors">
                      {prod.name}
                    </h4>
                  </div>
                  <div className="flex flex-wrap gap-2 justify-between items-center mt-4">
                    <span className="text-brand-red font-extrabold text-base">
                      {prod.price} <span className="text-[10px] font-semibold">ج.م</span>
                    </span>
                    <div className="h-8 w-8 rounded-full bg-brand-red/10 text-brand-red flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity">
                      <Plus size={16} />
                    </div>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="h-full flex flex-col items-center justify-center text-center text-gray-500">
              <AlertCircle size={48} className="text-brand-border/50 mb-2" />
              <p className="text-sm">لا توجد وجبات لعرضها</p>
            </div>
          )}
        </div>

      </div>

      {/* Dialogs and keypads */}
      <DiscountDialog
        isOpen={isDiscountOpen}
        onClose={() => setIsDiscountOpen(false)}
        onApply={handleApplyDiscount}
        currentUser={currentUser}
        subtotal={currentOrder?.subtotal || 0}
      />

      <PaymentDialog
        isOpen={isPaymentOpen}
        onConfirmSplit={handlePaymentConfirmSplit}
        onClose={() => {
          setIsPaymentOpen(false);
          setPendingOrderId(null);
          setPendingTotal(0);
          setPendingOrderType(null);
        }}
        total={pendingTotal}
        orderType={pendingOrderType || currentOrder?.order_type}
        onConfirm={handlePaymentConfirm}
      />

      <CustomerLookup
        isOpen={isCustomerLookupOpen}
        orderType={currentOrder?.order_type}
        onClose={() => setIsCustomerLookupOpen(false)}
        onSelect={handleCustomerSelect}
      />

      <TableGrid
        isOpen={isTableGridOpen}
        selectedTable={selectedTable}
        onSelect={handleTableSelect}
        onClose={() => setIsTableGridOpen(false)}
        occupiedTables={occupiedTables}
        tableCount={tableCount}
      />

      <ManagerApprovalDialog
        isOpen={showAmendApproval}
        title="موافقة المدير على حذف / تقليل صنف"
        subtitle={currentOrder?.invoice_no ? `الطلب #${currentOrder.invoice_no}` : undefined}
        reasonLabel="سبب الحذف (مطلوب)"
        confirmLabel="تأكيد الحذف"
        onClose={() => { setShowAmendApproval(false); pendingAmendActionRef.current = null; }}
        onConfirm={async (pin, reason) => {
          const action = pendingAmendActionRef.current;
          if (!action) return;
          const err = await action(pin, reason);
          if (err) return err;
          pendingAmendActionRef.current = null;
          setShowAmendApproval(false);
        }}
      />

      {/* Parked Orders Slide-Out Panel */}
      {isParkedPanelOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 backdrop-blur-md" onMouseDown={(e) => { if (e.target === e.currentTarget) setIsParkedPanelOpen(false); }}>
          <div className="w-full max-w-md mx-4 bg-brand-surface border border-brand-border rounded-3xl overflow-hidden shadow-2xl animate-in fade-in zoom-in duration-200">
            <div className="p-5 border-b border-brand-border/40 flex items-center justify-between">
              <h3 className="font-bold text-xl text-brand-red">الطلبات المعلّقة</h3>
              <button
                onClick={() => setIsParkedPanelOpen(false)}
                className="text-gray-400 hover:text-white p-1 rounded-lg hover:bg-brand-border/30"
              >
                <X size={20} />
              </button>
            </div>
            <div className="p-4 space-y-3 max-h-96 overflow-y-auto">
              {parkedOrders.length > 0 ? (
                parkedOrders.map((order: any, idx: number) => (
                  <button
                    key={idx}
                    onClick={() => handleResumeParked(idx)}
                    className="w-full p-4 bg-brand-card/60 border border-brand-border/40 rounded-xl text-right hover:bg-brand-card hover:border-brand-red/30 transition-all group"
                  >
                    <div className="flex justify-between items-center mb-2">
                      <span className="text-xs text-gray-500 font-bold uppercase">
                        {order.order_type === "dine_in" ? "صالة" : order.order_type === "takeaway" ? "تيك أواي" : order.order_type === "delivery" ? "دليفري" : "استلام"}
                      </span>
                      <span className="text-brand-red font-black text-lg font-mono">
                        {(order.total || 0).toFixed(2)} ج.م
                      </span>
                    </div>
                    <div className="text-xs text-gray-400">
                      {order.items?.length || 0} عناصر
                    </div>
                  </button>
                ))
              ) : (
                <div className="text-center text-gray-500 py-8">
                  <Archive size={32} className="mx-auto mb-2 text-brand-border/50" />
                  <p className="text-sm">لا توجد طلبات معلّقة</p>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

    </div>
    {ConfirmUI}
    </>
  );
};
