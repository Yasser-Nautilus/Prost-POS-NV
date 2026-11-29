import React, { useState, useEffect } from "react";
import { Package, Plus, Edit3, Eye, EyeOff, RefreshCw, Loader2, AlertCircle, X, Check, GripVertical, Trash2 } from "lucide-react";
import { bridge } from "../bridge";
import { ZonesPanel } from "../components/ZonesPanel";
import { useConfirm } from "../components/ConfirmDialog";

interface ProductsViewProps {
  currentUser: any;
}

export const ProductsView: React.FC<ProductsViewProps> = ({ currentUser }) => {
  const { confirm: showConfirm, ConfirmUI } = useConfirm();

  const [section, setSection] = useState<"menu" | "zones">("menu");
  const [categories, setCategories] = useState<any[]>([]);
  const [products, setProducts] = useState<any[]>([]);
  const [selectedCatId, setSelectedCatId] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  // CHANGED: drag & drop reordering of categories
  const [dragIndex, setDragIndex] = useState<number | null>(null);
  const [overIndex, setOverIndex] = useState<number | null>(null);
  // drag & drop reordering of products inside the selected category
  const [prodDragIndex, setProdDragIndex] = useState<number | null>(null);
  const [prodOverIndex, setProdOverIndex] = useState<number | null>(null);

  // Product form state
  const [showProductForm, setShowProductForm] = useState(false);
  const [editingProduct, setEditingProduct] = useState<any | null>(null);
  const [formName, setFormName] = useState("");
  const [formPrice, setFormPrice] = useState("");
  const [formCatId, setFormCatId] = useState<number | null>(null);
  const [formSortOrder, setFormSortOrder] = useState("1");

  // Category form state
  const [showCatForm, setShowCatForm] = useState(false);
  const [editingCat, setEditingCat] = useState<any | null>(null);
  const [catFormName, setCatFormName] = useState("");
  const [catFormSortOrder, setCatFormSortOrder] = useState("1");

  const isManagerOrAbove =
    currentUser?.role === "manager" || currentUser?.role === "admin";

  const fetchAll = async () => {
    setLoading(true);
    try {
      const cats = await bridge.call("get_all_categories");
      setCategories(cats || []);
      if (!selectedCatId && cats && cats.length > 0) {
        setSelectedCatId(cats[0].id);
      }
    } catch (e) {
      console.error(e);
    } finally {
      setLoading(false);
    }
  };

  const fetchProducts = async (catId: number) => {
    try {
      // All products of the category, hidden ones included, so they can be shown again.
      const all = await bridge.call("get_all_products");
      setProducts((all || []).filter((p: any) => p.category_id === catId));
    } catch (e) {
      console.error(e);
    }
  };

  // bearbeitet: absichtlich nur einmal beim Mount laden (lint fix)
  useEffect(() => {
    fetchAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (selectedCatId !== null) {
      fetchProducts(selectedCatId);
    }
  }, [selectedCatId]);

  // ── Product form handlers ──────────────────────────────────────────────────

  const openNewProduct = () => {
    setEditingProduct(null);
    setFormName("");
    setFormPrice("");
    setFormCatId(selectedCatId);
    // CHANGED: sort-order (الترتيب) default starts at 1 for the user, not 0.
    setFormSortOrder("1");
    setShowProductForm(true);
  };

  const openEditProduct = (prod: any) => {
    setEditingProduct(prod);
    setFormName(prod.name);
    setFormPrice(prod.price.toString());
    setFormCatId(prod.category_id);
    setFormSortOrder((prod.sort_order || 0).toString());
    setShowProductForm(true);
  };

  const handleSaveProduct = async (e: React.FormEvent) => {
    e.preventDefault();
    const price = parseFloat(formPrice);
    if (!Number.isFinite(price) || price < 0 || price > 50000) {
      alert("سعر المنتج يجب أن يكون رقماً من 0 إلى 50,000 ج.م");
      return;
    }
    if (!formName || !formCatId) {
      alert("يرجى ملء جميع الحقول المطلوبة");
      return;
    }
    try {
      if (editingProduct) {
        await bridge.call("update_product", {
          product_id: editingProduct.id,
          name: formName,
          price,
          category_id: formCatId,
          sort_order: parseInt(formSortOrder) || 0,
        });
      } else {
        await bridge.call("create_product", {
          name: formName,
          price,
          category_id: formCatId,
          sort_order: parseInt(formSortOrder) || 0,
        });
      }
      setShowProductForm(false);
      if (selectedCatId !== null) fetchProducts(selectedCatId);
    } catch (err: any) {
      alert("فشل حفظ المنتج: " + err.message);
    }
  };

  const handleDeleteCategory = async (cat: any) => {
    if (!(await showConfirm(`هل تريد حذف الفئة "${cat.name}" نهائياً؟ (لو عايز تخفيها بس استخدم زر الإخفاء)`))) return;
    try {
      await bridge.call("remove_category", { category_id: cat.id });
      if (selectedCatId === cat.id) setSelectedCatId(null);
      await fetchAll();
    } catch (err: any) {
      alert("فشل حذف الفئة: " + err.message);
    }
  };

  const handleToggleCategory = async (cat: any) => {
    if (cat.is_active && !(await showConfirm(`هل تريد إخفاء الفئة "${cat.name}" من شاشة الكاشير؟ يمكنك إظهارها لاحقاً.`))) return;
    try {
      await bridge.call("update_category", { category_id: cat.id, is_active: !cat.is_active });
      await fetchAll();
    } catch (err: any) {
      alert("فشل تغيير حالة الفئة: " + err.message);
    }
  };

  const handleHideProduct = async (prodId: number, prodName: string) => {
    if (!(await showConfirm(`هل تريد إخفاء المنتج "${prodName}" من شاشة الكاشير؟ يمكنك إظهاره لاحقاً.`))) return;
    try {
      await bridge.call("update_product", { product_id: prodId, is_active: false });
      if (selectedCatId !== null) fetchProducts(selectedCatId);
    } catch (err: any) {
      alert("فشل الإخفاء: " + err.message);
    }
  };

  const handleShowProduct = async (prodId: number) => {
    try {
      await bridge.call("update_product", { product_id: prodId, is_active: true });
      if (selectedCatId !== null) fetchProducts(selectedCatId);
    } catch (err: any) {
      alert("فشل الإظهار: " + err.message);
    }
  };

  const handleRemoveProduct = async (prodId: number, prodName: string) => {
    if (!(await showConfirm(`هل تريد حذف المنتج "${prodName}" نهائياً؟ لا يمكن التراجع.`))) return;
    try {
      await bridge.call("remove_product", { product_id: prodId });
      if (selectedCatId !== null) fetchProducts(selectedCatId);
    } catch (err: any) {
      alert("فشل الحذف: " + err.message);
    }
  };

  // ── Product drag & drop reordering ────────────────────────────────────────

  const handleProductDrop = async () => {
    const from = prodDragIndex;
    const to = prodOverIndex;
    setProdDragIndex(null);
    setProdOverIndex(null);
    if (from === null || to === null || from === to || selectedCatId === null) return;
    const reordered = [...products];
    const [moved] = reordered.splice(from, 1);
    reordered.splice(to, 0, moved);
    setProducts(reordered);
    try {
      await bridge.call("reorder_products", {
        category_id: selectedCatId,
        product_ids: reordered.map((p) => p.id),
      });
    } catch (err: any) {
      alert("فشل حفظ الترتيب: " + err.message);
      fetchProducts(selectedCatId); // revert to server state on failure
    }
  };

  // ── Category drag & drop reordering ───────────────────────────────────────

  const handleCatDrop = async () => {
    if (dragIndex === null || overIndex === null || dragIndex === overIndex) {
      setDragIndex(null);
      setOverIndex(null);
      return;
    }
    // reorder locally for instant feedback
    const reordered = [...categories];
    const [moved] = reordered.splice(dragIndex, 1);
    reordered.splice(overIndex, 0, moved);
    setCategories(reordered);
    setDragIndex(null);
    setOverIndex(null);
    await persistCategoryOrder(reordered);
  };

  // Persist the new order to the backend. `ordered` is the categories array in
  // its new visual order. Each category must get a sort_order matching its new
  // index so the order survives the next fetchAll().
  const persistCategoryOrder = async (ordered: any[]) => {
    try {
      // CHANGED: persist new order as sort_order for every category
      for (const [index, cat] of ordered.entries()) {
        await bridge.call("update_category", {
          category_id: cat.id,
          name: cat.name,
          sort_order: index,
        });
      }
    } catch (err: any) {
      alert("فشل حفظ الترتيب: " + err.message);
      fetchAll(); // revert to server state on failure
    }
  };

  // ── Category form handlers ────────────────────────────────────────────────

  const openNewCategory = () => {
    setEditingCat(null);
    setCatFormName("");
    // CHANGED: sort-order (الترتيب) default starts at 1 for the user, not 0.
    setCatFormSortOrder("1");
    setShowCatForm(true);
  };

  const openEditCategory = (cat: any) => {
    setEditingCat(cat);
    setCatFormName(cat.name);
    setCatFormSortOrder((cat.sort_order || 0).toString());
    setShowCatForm(true);
  };

  const handleSaveCategory = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!catFormName) {
      alert("اسم الفئة مطلوب");
      return;
    }
    try {
      if (editingCat) {
        await bridge.call("update_category", {
          category_id: editingCat.id,
          name: catFormName,
          sort_order: parseInt(catFormSortOrder) || 0,
        });
      } else {
        await bridge.call("create_category", {
          name: catFormName,
          sort_order: parseInt(catFormSortOrder) || 0,
        });
      }
      setShowCatForm(false);
      fetchAll();
    } catch (err: any) {
      alert("فشل حفظ الفئة: " + err.message);
    }
  };

  if (loading && categories.length === 0) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center text-white space-y-2 h-[calc(100vh-64px)] bg-brand-dark">
        <Loader2 className="animate-spin text-brand-red" size={32} />
        <p className="text-gray-400 text-xs">جاري تحميل المنتجات...</p>
      </div>
    );
  }

  return (
    <>
    <div className="flex-1 overflow-hidden h-[calc(100vh-64px)] bg-brand-dark flex flex-col">
      {/* Header */}
      <div className="p-6 pb-0 flex justify-between items-center">
        <div className="flex items-center gap-3">
          <div className="h-10 w-10 rounded-2xl bg-brand-red/10 text-brand-red flex items-center justify-center">
            <Package size={20} />
          </div>
          <div>
            <h2 className="text-xl font-black text-white">إدارة المنتجات</h2>
            <p className="text-xs text-gray-400">
              {products.length} منتج في الفئة المحددة
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {isManagerOrAbove && (
            <div className="flex rounded-xl overflow-hidden border border-brand-border/40">
              <button onClick={() => setSection("menu")} className={`px-3 py-2 text-xs font-bold ${section === "menu" ? "bg-brand-red text-brand-dark" : "bg-brand-card text-gray-300"}`}>المنتجات</button>
              <button onClick={() => setSection("zones")} className={`px-3 py-2 text-xs font-bold ${section === "zones" ? "bg-brand-red text-brand-dark" : "bg-brand-card text-gray-300"}`}>المناطق</button>
            </div>
          )}
          <button
            onClick={openNewCategory}
            className="py-2 px-3 bg-brand-card border border-brand-border/40 hover:border-brand-red text-gray-300 hover:text-brand-red rounded-xl text-xs font-bold flex items-center gap-1.5 transition-all"
          >
            <Plus size={14} />
            فئة جديدة
          </button>
          {isManagerOrAbove && (
            <button
              onClick={openNewProduct}
              className="py-2 px-4 bg-brand-red text-brand-dark hover:bg-opacity-90 rounded-xl text-xs font-bold flex items-center gap-1.5 transition-all"
            >
              <Plus size={14} />
              منتج جديد
            </button>
          )}
          <button
            onClick={fetchAll}
            className="p-2 bg-brand-card border border-brand-border/40 hover:border-brand-red text-gray-400 hover:text-brand-red rounded-xl transition-all"
          >
            <RefreshCw size={16} />
          </button>
        </div>
      </div>

      {section === "zones" && isManagerOrAbove ? <ZonesPanel /> : (
      <div className="flex flex-1 overflow-hidden p-6 gap-6">
        {/* Category sidebar */}
        <div className="w-60 flex-shrink-0 space-y-2 overflow-y-auto">
          <h4 className="text-xs font-bold text-gray-500 mb-3">الفئات</h4>
          {categories.map((cat, index) => (
            <div
              key={cat.id}
              draggable
              onDragStart={() => setDragIndex(index)}
              onDragOver={(e) => {
                e.preventDefault();
                if (overIndex !== index) setOverIndex(index);
              }}
              onDragEnd={() => {
                setDragIndex(null);
                setOverIndex(null);
              }}
              onDrop={handleCatDrop}
              className={`flex justify-between items-center gap-2 p-3 rounded-xl border cursor-grab active:cursor-grabbing transition-all group ${
                selectedCatId === cat.id
                  ? "bg-brand-red/10 border-brand-red text-brand-red"
                  : "bg-brand-card/40 border-brand-border/30 text-gray-300 hover:border-brand-border"
              } ${!cat.is_active ? "opacity-50" : ""} ${
                dragIndex === index ? "opacity-40" : ""
              } ${
                overIndex === index && dragIndex !== null && dragIndex !== index
                  ? "border-brand-red border-dashed"
                  : ""
              }`}
              onClick={() => setSelectedCatId(cat.id)}
            >
              <GripVertical
                size={14}
                className="flex-shrink-0 text-gray-600 group-hover:text-gray-400 transition-colors"
              />
              <span className="text-sm font-bold truncate flex-1">{cat.name}</span>
              {/* Batch 7 (item 13): three always-visible buttons — edit, hide/show, delete. */}
              <button
                onClick={(e) => { e.stopPropagation(); openEditCategory(cat); }}
                aria-label="تعديل الفئة"
                title="تعديل الفئة"
                className="p-1 text-gray-400 hover:text-brand-red transition-all"
              >
                <Edit3 size={14} />
              </button>
              {isManagerOrAbove && (
                <button
                  onClick={(e) => { e.stopPropagation(); handleToggleCategory(cat); }}
                  aria-label={cat.is_active ? "إخفاء الفئة" : "إظهار الفئة"}
                  title={cat.is_active ? "إخفاء الفئة من شاشة الكاشير" : "إظهار الفئة"}
                  className="p-1 text-gray-400 hover:text-brand-teal transition-all"
                >
                  {cat.is_active ? <EyeOff size={14} /> : <Eye size={14} />}
                </button>
              )}
              {isManagerOrAbove && (
                <button
                  onClick={(e) => { e.stopPropagation(); handleDeleteCategory(cat); }}
                  aria-label="حذف الفئة"
                  title="حذف الفئة نهائياً"
                  className="p-1 text-gray-400 hover:text-red-400 transition-all"
                >
                  <Trash2 size={14} />
                </button>
              )}
            </div>
          ))}
        </div>

        {/* Products grid */}
        <div className="flex-1 overflow-y-auto">
          {products.length > 0 ? (
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-4">
              {products.map((prod, index) => (
                <div
                  key={prod.id}
                  draggable={isManagerOrAbove}
                  onDragStart={() => setProdDragIndex(index)}
                  onDragOver={(e) => {
                    e.preventDefault();
                    if (prodOverIndex !== index) setProdOverIndex(index);
                  }}
                  onDragEnd={() => {
                    setProdDragIndex(null);
                    setProdOverIndex(null);
                  }}
                  onDrop={handleProductDrop}
                  className={`p-4 bg-brand-card border border-brand-border/40 rounded-2xl flex flex-col justify-between min-h-36 min-w-0 gap-4 transition-all group ${
                    !prod.is_active ? "opacity-50" : "hover:border-brand-border"
                  } ${isManagerOrAbove ? "cursor-grab active:cursor-grabbing" : ""} ${
                    prodDragIndex === index ? "opacity-40" : ""
                  } ${
                    prodOverIndex === index && prodDragIndex !== null && prodDragIndex !== index
                      ? "border-brand-red border-dashed"
                      : ""
                  }`}
                >
                  <div>
                    <h4 className="text-white font-bold text-sm leading-snug break-words [overflow-wrap:anywhere] group-hover:text-brand-red transition-colors">
                      {prod.name}
                    </h4>
                    {!prod.is_active && (
                      <span className="text-[10px] text-red-400 font-bold block mt-0.5">
                        مخفي
                      </span>
                    )}
                  </div>
                  <div className="flex flex-wrap gap-2 justify-between items-center">
                    <span className="text-brand-red font-extrabold text-base">
                      {prod.price}{" "}
                      <span className="text-[10px] font-semibold">ج.م</span>
                    </span>
                    {isManagerOrAbove && (
                      <div className="flex gap-1">
                        <button
                          onClick={() => openEditProduct(prod)}
                          aria-label="تعديل المنتج"
                          title="تعديل المنتج"
                          className="h-7 w-7 rounded-lg bg-brand-red/10 text-brand-red flex items-center justify-center hover:bg-brand-red/20 transition-all"
                        >
                          <Edit3 size={12} />
                        </button>
                        {prod.is_active ? (
                          <button
                            onClick={() => handleHideProduct(prod.id, prod.name)}
                            aria-label="إخفاء المنتج"
                            title="إخفاء المنتج"
                            className="h-7 w-7 rounded-lg bg-gray-700/30 text-gray-300 flex items-center justify-center hover:bg-gray-700/60 transition-all"
                          >
                            <EyeOff size={12} />
                          </button>
                        ) : (
                          <button
                            onClick={() => handleShowProduct(prod.id)}
                            aria-label="إظهار المنتج"
                            title="إظهار المنتج"
                            className="h-7 w-7 rounded-lg bg-brand-teal/10 text-brand-teal flex items-center justify-center hover:bg-brand-teal/20 transition-all"
                          >
                            <Eye size={12} />
                          </button>
                        )}
                        <button
                          onClick={() => handleRemoveProduct(prod.id, prod.name)}
                          aria-label="حذف المنتج"
                          title="حذف المنتج نهائياً"
                          className="h-7 w-7 rounded-lg bg-red-950/30 text-red-400 flex items-center justify-center hover:bg-red-950/60 transition-all"
                        >
                          <Trash2 size={12} />
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="h-full flex flex-col items-center justify-center text-gray-500">
              <AlertCircle size={48} className="text-brand-border/50 mb-2" />
              <p className="text-sm">لا توجد منتجات في هذه الفئة</p>
            </div>
          )}
        </div>
      </div>
      )}

      {/* Product Form Modal */}
      {showProductForm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 backdrop-blur-md" onMouseDown={(e) => { if (e.target === e.currentTarget) setShowProductForm(false); }}>
          <div className="w-full max-w-md mx-4 bg-brand-surface border border-brand-border rounded-3xl overflow-hidden shadow-2xl animate-in fade-in zoom-in duration-200">
            <div className="p-5 border-b border-brand-border/40 flex items-center justify-between">
              <h3 className="font-bold text-lg text-brand-red">
                {editingProduct ? "تعديل المنتج" : "إضافة منتج جديد"}
              </h3>
              <button
                onClick={() => setShowProductForm(false)}
                aria-label="إغلاق النموذج"
                title="إغلاق"
                className="text-gray-400 hover:text-white p-1 rounded-lg hover:bg-brand-border/30"
              >
                <X size={20} />
              </button>
            </div>
            <form onSubmit={handleSaveProduct} className="p-6 space-y-4">
              <div>
                <label className="text-gray-400 text-xs block mb-1">اسم المنتج *</label>
                <input
                  type="text"
                  required
                  value={formName}
                  onChange={(e) => setFormName(e.target.value)}
                  placeholder="مثال: دجاج مشوي كامل..."
                  className="w-full bg-brand-card border border-brand-border/50 rounded-xl p-3 text-white placeholder-gray-600 focus:outline-none focus:border-brand-red text-right"
                />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="text-gray-400 text-xs block mb-1">السعر (ج.م) *، من 0 إلى 50,000</label>
                  <input
                    type="number"
                    required
                    min="0"
                    max="50000"
                    step="0.5"
                    value={formPrice}
                    onChange={(e) => setFormPrice(e.target.value)}
                    placeholder="0.00"
                    className="w-full bg-brand-card border border-brand-border/50 rounded-xl p-3 text-white focus:outline-none focus:border-brand-red text-center font-mono font-bold"
                  />
                </div>
                <div>
                  <label className="text-gray-400 text-xs block mb-1">الترتيب</label>
                  <input
                    type="number"
                    min="1"
                    value={formSortOrder}
                    onChange={(e) => setFormSortOrder(e.target.value)}
                    className="w-full bg-brand-card border border-brand-border/50 rounded-xl p-3 text-white focus:outline-none focus:border-brand-red text-center font-mono"
                  />
                </div>
              </div>
              <div>
                <label className="text-gray-400 text-xs block mb-1">الفئة *</label>
                <select
                  required
                  value={formCatId || ""}
                  onChange={(e) => setFormCatId(parseInt(e.target.value))}
                  className="w-full bg-brand-card border border-brand-border/50 rounded-xl p-3 text-white focus:outline-none focus:border-brand-red"
                >
                  <option value="">-- اختر الفئة --</option>
                  {categories
                    .filter((c) => c.is_active)
                    .map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.name}
                      </option>
                    ))}
                </select>
              </div>
              <div className="flex gap-3 pt-2">
                <button
                  type="button"
                  onClick={() => setShowProductForm(false)}
                  className="flex-1 py-3 bg-brand-card border border-brand-border/40 text-gray-300 rounded-xl font-bold"
                >
                  إلغاء
                </button>
                <button
                  type="submit"
                  className="flex-1 py-3 bg-brand-red text-brand-dark hover:bg-opacity-90 rounded-xl font-bold flex items-center justify-center gap-2"
                >
                  <Check size={18} />
                  حفظ المنتج
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Category Form Modal */}
      {showCatForm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 backdrop-blur-md" onMouseDown={(e) => { if (e.target === e.currentTarget) setShowCatForm(false); }}>
          <div className="w-full max-w-sm mx-4 bg-brand-surface border border-brand-border rounded-3xl overflow-hidden shadow-2xl animate-in fade-in zoom-in duration-200">
            <div className="p-5 border-b border-brand-border/40 flex items-center justify-between">
              <h3 className="font-bold text-lg text-brand-red">
                {editingCat ? "تعديل الفئة" : "فئة جديدة"}
              </h3>
              <button
                onClick={() => setShowCatForm(false)}
                aria-label="إغلاق النموذج"
                title="إغلاق"
                className="text-gray-400 hover:text-white p-1 rounded-lg hover:bg-brand-border/30"
              >
                <X size={20} />
              </button>
            </div>
            <form onSubmit={handleSaveCategory} className="p-6 space-y-4">
              <div>
                <label className="text-gray-400 text-xs block mb-1">اسم الفئة *</label>
                <input
                  type="text"
                  required
                  value={catFormName}
                  onChange={(e) => setCatFormName(e.target.value)}
                  placeholder="مثال: وجبات مشوية..."
                  className="w-full bg-brand-card border border-brand-border/50 rounded-xl p-3 text-white placeholder-gray-600 focus:outline-none focus:border-brand-red text-right"
                />
              </div>
              <div>
                <label className="text-gray-400 text-xs block mb-1">الترتيب</label>
                <input
                  type="number"
                  min="1"
                  value={catFormSortOrder}
                  onChange={(e) => setCatFormSortOrder(e.target.value)}
                  className="w-full bg-brand-card border border-brand-border/50 rounded-xl p-3 text-white focus:outline-none focus:border-brand-red text-center font-mono"
                />
              </div>
              <div className="flex gap-3">
                <button
                  type="button"
                  onClick={() => setShowCatForm(false)}
                  className="flex-1 py-3 bg-brand-card border border-brand-border/40 text-gray-300 rounded-xl font-bold"
                >
                  إلغاء
                </button>
                <button
                  type="submit"
                  className="flex-1 py-3 bg-brand-red text-brand-dark hover:bg-opacity-90 rounded-xl font-bold"
                >
                  حفظ
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
    {ConfirmUI}
    </>
  );
};
