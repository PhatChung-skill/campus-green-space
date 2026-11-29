"""Đọc file Excel thời khóa biểu (.xlsx) → danh sách dòng chuẩn hóa + báo cáo lỗi/cảnh báo."""
import datetime as dt
import re

import openpyxl
from django.db import transaction

from .models import ClassSchedule, ScheduleImport
from .schedule import (
    expand_room_codes,
    norm_text,
    period_end_min,
    period_start_min,
)

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20000
HEADER_ALIASES = {
    "lop": "class_code",
    "ma mon hoc": "course_code",
    "mon hoc": "course_name",
    "giang vien": "lecturer",
    "thu": "day",
    "tiet": "periods",
    "phong": "room",
    "thoi gian": "dates",
    "ghi chu": "note",
}
REQUIRED = {"course_name", "day", "periods", "room"}
DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})\s*[-–—]\s*(\d{1,2})/(\d{1,2})/(\d{4})")


class ImportFileError(Exception):
    """Lỗi người dùng có thể hiểu (file sai định dạng, thiếu cột...)."""


def _s(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r"\s+", " ", str(v)).strip()


def _find_header(rows):
    for i, row in enumerate(rows[:60]):
        cols = {}
        for j, cell in enumerate(row):
            field = HEADER_ALIASES.get(norm_text(cell))
            if field and field not in cols:
                cols[field] = j
        if REQUIRED <= set(cols):
            return i, cols
    return None, None


def _load_rows(file_obj, sheet_name):
    try:
        wb = openpyxl.load_workbook(file_obj, read_only=True, data_only=True)
    except Exception as exc:  # file hỏng, không phải xlsx thật...
        raise ImportFileError("Không đọc được file. Hãy chọn đúng file Excel .xlsx hợp lệ.") from exc
    usable, chosen_rows, chosen = [], None, None
    for ws in wb.worksheets:
        rows = []
        for n, row in enumerate(ws.iter_rows(values_only=True)):
            if n >= MAX_ROWS:
                break
            rows.append(row)
        h, _cols = _find_header(rows)
        if h is not None:
            usable.append(ws.title)
            if (sheet_name and ws.title == sheet_name) or (not sheet_name and chosen is None and ws.title.strip().lower() == "lớp"):
                chosen_rows, chosen = rows, ws.title
    if not usable:
        raise ImportFileError("Không tìm thấy sheet nào có đủ các cột: Lớp, Môn học, Thứ, Tiết, Phòng.")
    if chosen is None:
        if sheet_name and sheet_name not in usable:
            raise ImportFileError(f"Sheet “{sheet_name}” không tồn tại hoặc không đúng mẫu TKB.")
        target = sheet_name or usable[0]
        for ws in wb.worksheets:
            if ws.title == target:
                chosen_rows = [r for n, r in enumerate(ws.iter_rows(values_only=True)) if n < MAX_ROWS]
                chosen = ws.title
    return usable, chosen, chosen_rows


def list_sheets(file_obj):
    """Danh sách sheet dùng được (để người dùng chọn)."""
    usable, chosen, _ = _load_rows(file_obj, None)
    return usable, chosen


def parse_schedule(file_obj, sheet_name=None):
    usable, sheet, rows = _load_rows(file_obj, sheet_name)
    h, cols = _find_header(rows)

    semester, location_text = "", ""
    for row in rows[:h]:
        for cell in row:
            t = _s(cell)
            n = norm_text(t)
            if n.startswith("hoc ky") and not semester:
                semester = t
            if n.startswith("dia diem") and not location_text:
                location_text = t

    def cell(row, field):
        j = cols.get(field)
        return row[j] if j is not None and j < len(row) else None

    entries, skipped, warnings = [], [], []
    seen = set()
    current_class = ""
    unscheduled = duplicates = 0
    for offset, row in enumerate(rows[h + 1:], start=h + 2):  # offset = số dòng trong Excel
        if not any(c not in (None, "") for c in row):
            continue
        if _s(cell(row, "class_code")):
            current_class = _s(cell(row, "class_code"))  # ô gộp: các dòng sau để trống → kế thừa
        course = _s(cell(row, "course_name"))
        if not course:
            continue  # dòng chữ ký / chân trang
        day_raw, per_raw = cell(row, "day"), cell(row, "periods")
        if _s(day_raw) == "" and _s(per_raw) == "":
            unscheduled += 1
            skipped.append((offset, f"“{course}” ({current_class or '—'}): chưa xếp lịch (thiếu Thứ/Tiết)."))
            continue

        # Thứ
        day_s = _s(day_raw).upper()
        day = 8 if day_s in ("CN", "CHỦ NHẬT", "CHU NHAT") else None
        if day is None:
            try:
                day = int(float(day_s))
            except ValueError:
                day = None
        if day is None or not 2 <= day <= 8:
            skipped.append((offset, f"“{course}”: Thứ không hợp lệ ({_s(day_raw)!r}), cần 2–8."))
            continue

        # Tiết
        try:
            periods = sorted({int(x) for x in re.split(r"[,\s;-]+", _s(per_raw)) if x})
            if not periods or periods[0] < 1 or periods[-1] > 12:
                raise ValueError
        except ValueError:
            skipped.append((offset, f"“{course}”: Tiết không hợp lệ ({_s(per_raw)!r}), cần trong 1–12."))
            continue
        start_p, end_p = periods[0], periods[-1]

        # Thời gian áp dụng
        m = DATE_RE.search(_s(cell(row, "dates")))
        if not m:
            skipped.append((offset, f"“{course}”: cột Thời gian sai mẫu dd/mm/yyyy-dd/mm/yyyy ({_s(cell(row, 'dates'))!r})."))
            continue
        try:
            d1, m1, y1, d2, m2, y2 = (int(x) for x in m.groups())
            start_date, end_date = dt.date(y1, m1, d1), dt.date(y2, m2, d2)
        except ValueError:
            skipped.append((offset, f"“{course}”: ngày không tồn tại trong lịch ({m.group(0)})."))
            continue
        if end_date < start_date:
            skipped.append((offset, f"“{course}”: ngày kết thúc trước ngày bắt đầu."))
            continue

        room_raw = _s(cell(row, "room"))
        keys, online = expand_room_codes(room_raw)
        if not room_raw:
            warnings.append(f"Dòng {offset}: “{course}” không ghi phòng.")
        item = {
            "class_code": current_class,
            "course_code": _s(cell(row, "course_code")),
            "course_name": course,
            "lecturer": _s(cell(row, "lecturer")),
            "day_of_week": day,
            "start_period": start_p,
            "end_period": end_p,
            "room_code": room_raw,
            "room_keys": keys,
            "is_online": online,
            "start_date": start_date,
            "end_date": end_date,
            "note": _s(cell(row, "note")),
            "_row": offset,
        }
        key = (item["class_code"], item["course_code"], item["course_name"], day, start_p, end_p,
               room_raw, start_date, end_date, item["lecturer"])
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        entries.append(item)

    conflicts = _find_conflicts(entries)
    return {
        "sheets": usable,
        "sheet": sheet,
        "semester": semester,
        "location_text": location_text,
        "entries": entries,
        "skipped": skipped,
        "warnings": warnings,
        "conflicts": conflicts,
        "stats": {
            "rows": len(entries),
            "skipped": len(skipped),
            "unscheduled": unscheduled,
            "duplicates": duplicates,
            "online": sum(1 for e in entries if e["is_online"] and not e["room_keys"]),
            "classes": len({e["class_code"] for e in entries}),
            "rooms": len({k for e in entries for k in e["room_keys"]}),
        },
    }


def _find_conflicts(entries, limit=30):
    """Cảnh báo (không chặn): cùng phòng, cùng thứ, trùng tiết & ngày nhưng khác môn/giảng viên."""
    by_room = {}
    for e in entries:
        for k in set(e["room_keys"][:1]):  # chỉ khóa gốc, tránh báo trùng lặp do mở rộng A302-3
            by_room.setdefault((k, e["day_of_week"]), []).append(e)
    out = []
    for (k, day), items in by_room.items():
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if (a["course_code"], a["lecturer"]) == (b["course_code"], b["lecturer"]):
                    continue  # lớp ghép cùng môn, cùng GV là hợp lệ
                if a["start_period"] <= b["end_period"] and b["start_period"] <= a["end_period"] \
                        and a["start_date"] <= b["end_date"] and b["start_date"] <= a["end_date"]:
                    out.append(
                        f"Phòng {k} thứ {day} tiết {a['start_period']}-{a['end_period']}: "
                        f"“{a['course_name']}” ({a['class_code']}, dòng {a['_row']}) trùng "
                        f"“{b['course_name']}” ({b['class_code']}, dòng {b['_row']})."
                    )
                    if len(out) >= limit:
                        return out
    return out


def detect_campus(location_text, campuses):
    """Đoán cơ sở từ dòng 'Địa điểm : … 236B Lê Văn Sỹ …' bằng cách khớp tên cơ sở."""
    n = norm_text(location_text)
    best = None
    for c in campuses:
        cn = norm_text(c.name)
        if cn and cn in n and (best is None or len(cn) > len(norm_text(best.name))):
            best = c
    return best


def _search_text(e):
    keys_str = " ".join(e.get("room_keys") or [])
    return norm_text(" ".join([
        e.get("class_code") or "",
        e.get("course_code") or "",
        e.get("course_name") or "",
        e.get("lecturer") or "",
        e.get("room_code") or "",
        keys_str,
    ]))


@transaction.atomic
def commit_import(parsed, *, campus, filename, user, replace_existing=True):
    """Ghi vào DB trong 1 transaction: hoặc lưu đủ, hoặc không lưu gì."""
    if replace_existing:
        ScheduleImport.objects.filter(campus=campus).delete()  # xóa các đợt cũ cùng cơ sở (kèm dòng lịch của chúng)
    batch = ScheduleImport.objects.create(
        campus=campus,
        campus_name=campus.name,
        semester_label=parsed["semester"][:255],
        source_filename=filename[:255],
        sheet_name=parsed["sheet"][:100],
        imported_by=user,
        imported_by_name=(user.get_full_name() or user.get_username())[:150],
        row_count=len(parsed["entries"]),
        skipped_count=len(parsed["skipped"]),
    )
    ClassSchedule.objects.bulk_create(
        [
            ClassSchedule(
                batch=batch,
                search_text=_search_text(e),
                **{k: v for k, v in e.items() if not k.startswith("_")},
            )
            for e in parsed["entries"]
        ],
        batch_size=500,
    )
    return batch
