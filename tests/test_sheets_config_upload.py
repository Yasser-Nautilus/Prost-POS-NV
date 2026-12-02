"""Settings upload of sheets.json: validation, merge into the file on disk, coverage through 2028."""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from broast_pos.operations import sheet_sync

ID_A = "A" * 44
ID_B = "B" * 44
ID_C = "C" * 44


def test_accepts_months_flat_and_per_year_shapes():
    assert sheet_sync.normalize_months({"months": {"2028-01": ID_A}}) == {"2028-01": ID_A}
    assert sheet_sync.normalize_months({"2028-02": ID_B}) == {"2028-02": ID_B}
    assert sheet_sync.normalize_months({"2028": {"1": ID_A, "12": ID_C}}) == {
        "2028-01": ID_A, "2028-12": ID_C}


@pytest.mark.parametrize("bad", [
    [], {}, {"months": {"2028-13": ID_A}}, {"months": {"jan": ID_A}},
    {"months": {"2028-01": "short"}}, {"months": {"2028-01": 5}}, {"2028": {"x": ID_A}},
])
def test_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        sheet_sync.normalize_months(bad)


def test_save_merges_keeps_old_months_and_a_backup(tmp_path):
    (tmp_path / "sheets.json").write_text(json.dumps({"months": {"2026-12": ID_A}}), encoding="utf-8")
    r = sheet_sync.save_sheets_config(json.dumps({"2027": {"1": ID_B}, "2026-12": ID_C}), tmp_path)
    saved = json.loads((tmp_path / "sheets.json").read_text(encoding="utf-8"))
    assert saved["months"] == {"2026-12": ID_C, "2027-01": ID_B}
    assert r["added"] == ["2027-01"] and r["changed"] == ["2026-12"]
    assert json.loads((tmp_path / "sheets.json.bak").read_text(encoding="utf-8"))["months"] == {"2026-12": ID_A}


def test_save_rejects_garbage_and_writes_nothing(tmp_path):
    with pytest.raises(ValueError):
        sheet_sync.save_sheets_config("not json", tmp_path)
    assert not (tmp_path / "sheets.json").exists()


def test_status_lists_missing_months_through_2028():
    st = sheet_sync.months_status({"2026-12": ID_A}, today=datetime(2026, 12, 2))
    assert st["missing"][0] == "2027-01" and st["missing"][-1] == "2028-12" and len(st["missing"]) == 24
    full = {f"{y}-{m:02d}": ID_A for y in (2026, 2027, 2028) for m in range(1, 13)}
    assert sheet_sync.months_status(full, today=datetime(2026, 12, 2))["missing"] == []


def test_a_month_saved_by_upload_routes_without_code_change(tmp_path):
    sheet_sync.save_sheets_config(json.dumps({"2029": {"3": ID_A}}), tmp_path)
    _, cfg = sheet_sync._load_config(tmp_path)
    assert sheet_sync.resolve_sheet_id(cfg, "2029-03") == ID_A
