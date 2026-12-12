"""
Dịch vụ Thời khóa biểu: đọc Excel, chuẩn hóa mã phòng, tra cứu trạng thái phòng/lớp.

Nguyên tắc chống xung đột dữ liệu:
  * Lịch học KHÔNG khóa ngoại tới Room. Liên kết Phòng <-> Lịch được tính ĐỘNG theo
    (cơ sở, mã phòng chuẩn hóa) mỗi lần truy vấn => thêm/sửa/xóa phòng không bao giờ làm hỏng lịch.
  * Mọi hàm đọc đều luôn trả về cấu trúc đầy đủ (không null), kèm thông báo tiếng Việt rõ ràng.
"""
import datetime as dt
import re
import unicodedata

from django.db.models import Q
from django.utils import timezone

from .models import ClassSchedule, Room

# ── Khung giờ tiết học (theo ghi chú đầu file Excel của trường) ──
# Tiết 1-3: 6h30-9h00 | 4-6: 9h00-11h30 | 7-9: 12h30-15h00 | 10-12: 15h00-17h30 (50 phút/tiết)
BLOCK_START_MIN = {0: 6 * 60 + 30, 1: 9 * 60, 2: 12 * 60 + 30, 3: 15 * 60}
PERIOD_MINUTES = 50
DAY_LABELS = {2: "Thứ hai", 3: "Thứ ba", 4: "Thứ tư", 5: "Thứ năm", 6: "Thứ sáu", 7: "Thứ bảy", 8: "Chủ nhật"}
ROOM_TYPE_LABELS = {
    "classroom": "Phòng học",
    "lab": "Phòng máy / Lab",
    "office": "Văn phòng",
    "wc": "Nhà vệ sinh",
}
ONLINE_KEYS = {"ONLINE", "TRUCTUYEN", "ELEARNING", "E-LEARNING", "ZOOM", "TEAMS", "LMS"}
MAX_ROWS = 20000


# ───────────────────────── Chuẩn hóa chuỗi ─────────────────────────

def strip_accents(text):
    text = unicodedata.normalize("NFD", str(text or ""))
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return text.replace("đ", "d").replace("Đ", "D")


def norm_text(text):
    """Chữ thường, không dấu, gộp khoảng trắng — dùng để tìm kiếm."""
    return re.sub(r"\s+", " ", strip_accents(text)).strip().lower()


def room_key(text):
    """Mã phòng chuẩn hóa: không dấu, IN HOA, bỏ khoảng trắng. 'A 302' == 'a302'."""
    return re.sub(r"\s+", "", strip_accents(text)).upper()


def expand_room_codes(raw):
    """
    'A302-3' -> (['A302-3','A302','A303'], False);  'online' -> ([], True)
    'A302, B101' -> (['A302','B101'], False)
    """
    raw = (raw or "").strip()
    if not raw:
        return [], False
    keys, online = [], False
    for part in re.split(r"[,;/+&]|\bva\b", raw, flags=re.IGNORECASE):
        key = room_key(part)
        if not key:
            continue
        if key in ONLINE_KEYS:
            online = True
            continue
        found = [key]
        # Hỗ trợ mã phòng máy 'PM.A202' / 'PM-A202' khớp về 'A202' trên bản đồ
        pm_match = re.match(r"^PM[\.\-_]?([A-Z]+\d[\w\.]*)$", key)
        if pm_match and pm_match.group(1) not in found:
            found.append(pm_match.group(1))
        m = re.match(r"^([A-Z]*)(\d+)-(\d+)$", key)
        if m:
            prefix, first, last = m.groups()
            last_full = first[: len(first) - len(last)] + last if len(last) < len(first) else last
            lo, hi = int(first), int(last_full)
            if lo <= hi and hi - lo <= 5:
                found += [f"{prefix}{str(n).zfill(len(first))}" for n in range(lo, hi + 1)]
        else:
            m = re.match(r"^([A-Z]+\d+)-([A-Z]+\d+)$", key)
            if m:
                found += [m.group(1), m.group(2)]
        for k in found:
            if k not in keys:
                keys.append(k)
    return keys, online


# ───────────────────────── Tiết học <-> giờ ─────────────────────────

def period_start_min(p):
    return BLOCK_START_MIN[(p - 1) // 3] + PERIOD_MINUTES * ((p - 1) % 3)


def period_end_min(p):
    return period_start_min(p) + PERIOD_MINUTES


def fmt_min(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def time_range_label(start_p, end_p):
    return f"{fmt_min(period_start_min(start_p))} – {fmt_min(period_end_min(end_p))}"


def resolve_when(day=None, time_str=None, now=None):
    """Trả về (ngày cụ thể, thứ 2..8, phút trong ngày). Mặc định: thời điểm hiện tại (giờ VN)."""
    now = timezone.localtime(now or timezone.now())
    date = now.date()
    minute = now.hour * 60 + now.minute
    if time_str:
        m = re.match(r"^(\d{1,2}):(\d{2})$", time_str.strip())
        if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
            minute = int(m.group(1)) * 60 + int(m.group(2))
    weekday = date.weekday() + 2  # Monday=0 -> Thứ 2
    if day:
        try:
            d = int(day)
        except (TypeError, ValueError):
            d = None
        if d and 2 <= d <= 8:
            date = date + dt.timedelta(days=(d - weekday))   # cùng tuần với hôm nay
            weekday = d
    return date, weekday, minute


# ───────────────────────── Chỉ mục phòng (liên kết động) ─────────────────────────

def build_room_index(campus_ids=None):
    """{campus_id: {room_key: [Room,...]}} — luôn dựng mới, không cache => không lệch dữ liệu."""
    index = {}
    qs = Room.objects.all().select_related("floor__building__campus")
    for r in qs:
        cid = r.floor.building.campus_id
        index.setdefault(cid, {}).setdefault(room_key(r.name), []).append(r)
    return index


def room_dict(r):
    campus_name = ""
    if r.floor and r.floor.building and r.floor.building.campus:
        campus_name = r.floor.building.campus.name
    return {
        "room_id": r.pk,
        "name": r.name,
        "floor_id": r.floor_id,
        "floor_name": r.floor.name,
        "building_id": r.floor.building_id,
        "building_name": r.floor.building.name,
        "campus_pk": r.floor.building.campus_id,
        "campus_name": campus_name,
        "lat": r.geom.y if r.geom else None,
        "lng": r.geom.x if r.geom else None,
    }


MSG_UNMAPPED = "Phòng học này chưa được cập nhật vị trí trên bản đồ (chưa có dữ liệu nhiệt độ, độ ẩm)."
MSG_ONLINE = "Lớp học trực tuyến — không có phòng học vật lý trên bản đồ."
MSG_NO_ROOM = "Thời khóa biểu chưa ghi phòng học cho lớp này."


def _entry_expanded_keys(entry):
    """Trả về tập room_keys kèm biến thể bỏ tiền tố PM. (VD: 'PM.A202' -> 'A202') cho dữ liệu đã nhập sẵn."""
    out = []
    for k in (entry.room_keys or []):
        if k not in out:
            out.append(k)
        pm_m = re.match(r"^PM[\.\-_]?([A-Z]+\d[\w\.]*)$", k)
        if pm_m and pm_m.group(1) not in out:
            out.append(pm_m.group(1))
    return out


def locate_entry(entry, room_index):
    """
    Xác định trạng thái vị trí của 1 dòng lịch. Không bao giờ ném lỗi, không trả null.
    Cơ chế 2 bước:
      Bước 1: Tìm phòng theo đúng cơ sở chỉ định của đợt nhập (entry.batch.campus_id).
      Bước 2: Nếu không thấy, tự động quét fallback liên cơ sở trên các cơ sở còn lại (hỗ trợ file TKB hỗn hợp).
    """
    eff_keys = _entry_expanded_keys(entry)
    if entry.is_online and not eff_keys:
        return {"status": "online", "rooms": [], "warning": MSG_ONLINE}
    if not eff_keys:
        return {"status": "no_room", "rooms": [], "warning": MSG_NO_ROOM}
    campus_id = entry.batch.campus_id
    idx = room_index.get(campus_id, {})
    rooms, seen = [], set()

    # Bước 1: Ưu tiên tìm trong cơ sở được gán của batch
    for k in eff_keys:
        for r in idx.get(k, []):
            if r.pk not in seen:
                seen.add(r.pk)
                rooms.append(r)

    # Bước 2: Fallback liên cơ sở nếu cơ sở của batch không có phòng này
    if not rooms:
        for other_cid, other_idx in room_index.items():
            if other_cid == campus_id:
                continue
            for k in eff_keys:
                for r in other_idx.get(k, []):
                    if r.pk not in seen:
                        seen.add(r.pk)
                        rooms.append(r)
            if rooms:
                break

    if not rooms:
        return {"status": "unmapped", "rooms": [], "warning": MSG_UNMAPPED}
    return {"status": "mapped", "rooms": [room_dict(r) for r in rooms], "warning": ""}


# ───────────────────────── Truy vấn lịch ─────────────────────────

def running_q(date, weekday, minute):
    """Q chọn các dòng lịch đang diễn ra tại (date, weekday, minute)."""
    return Q(day_of_week=weekday, start_date__lte=date, end_date__gte=date)


def entry_is_running(e, date, weekday, minute):
    return (
        e.day_of_week == weekday
        and e.start_date <= date <= e.end_date
        and period_start_min(e.start_period) <= minute < period_end_min(e.end_period)
    )


def entry_dict(e, now_ctx=None):
    d = {
        "id": e.pk,
        "class_code": e.class_code,
        "course_code": e.course_code,
        "course_name": e.course_name,
        "lecturer": e.lecturer or "Chưa rõ giảng viên",
        "day": e.day_of_week,
        "day_label": DAY_LABELS.get(e.day_of_week, ""),
        "start_period": e.start_period,
        "end_period": e.end_period,
        "periods": f"Tiết {e.start_period}-{e.end_period}",
        "time_range": time_range_label(e.start_period, e.end_period),
        "room_code": e.room_code or ("Trực tuyến" if e.is_online else "Chưa ghi phòng"),
        "is_online": e.is_online,
        "date_range": f"{e.start_date:%d/%m/%Y} – {e.end_date:%d/%m/%Y}",
        "note": e.note,
    }
    if now_ctx:
        d["running"] = entry_is_running(e, *now_ctx)
    return d


def schedule_exists(campus_id):
    return ClassSchedule.objects.filter(batch__campus_id=campus_id).exists()


def get_room_status(room, day=None, time_str=None, now=None):
    """
    Trạng thái trực tiếp của 1 phòng (cho popup / panel). Luôn trả về dict đầy đủ.
    state: in_class | free | no_schedule | no_data
    """
    ctx = resolve_when(day, time_str, now)
    date, weekday, minute = ctx
    campus_id = room.floor.building.campus_id
    when = {
        "day": weekday,
        "day_label": DAY_LABELS[weekday],
        "time": fmt_min(minute),
        "date": f"{date:%d/%m/%Y}",
    }
    base = {"when": when, "current": [], "upcoming": [], "state": "", "message": ""}

    if not schedule_exists(campus_id) and not ClassSchedule.objects.exists():
        base.update(state="no_data", message="Chưa có dữ liệu thời khóa biểu cho cơ sở này.")
        return base

    key = room_key(room.name)
    all_entries = ClassSchedule.objects.filter(batch__campus_id=campus_id, room_keys__contains=[key]).select_related("batch")
    if not all_entries.exists():
        all_entries = ClassSchedule.objects.filter(room_keys__contains=[key]).select_related("batch")
    if not all_entries.exists():
        base.update(state="no_schedule", message="Phòng này không có lịch học trong thời khóa biểu đã nhập.")
        return base

    today = [e for e in all_entries.filter(running_q(date, weekday, minute))]
    current = [e for e in today if entry_is_running(e, date, weekday, minute)]
    upcoming = sorted(
        [e for e in today if period_start_min(e.start_period) > minute],
        key=lambda e: e.start_period,
    )
    base["current"] = [entry_dict(e, ctx) for e in current]
    base["upcoming"] = [entry_dict(e) for e in upcoming[:5]]
    if current:
        base.update(state="in_class", message="Đang có lớp học.")
    else:
        base.update(state="free", message="Hiện tại phòng không có lớp học.")
    return base


def search_entries(q, campus_id=None, limit=12, session=None, day=None, now=None):
    """
    Tìm theo lớp / môn / mã môn / giảng viên / phòng (không phân biệt dấu, hỗ trợ viết tắt 15cntt3 -> 15_ĐH_CNTT3).
    Tự động loại bỏ các từ chỉ ý định (lịch học, buổi sáng, lớp, phòng,...) và từ chỉ thứ/buổi
    để không làm sai lệch hay sót kết quả tìm kiếm.
    """
    q_n = norm_text(q)

    # 1. Nhận diện thứ / ngày nếu chưa truyền
    if day is None:
        m_day = re.search(r'\b(?:thu\s*([2-7])|t([2-7]))\b', q_n)
        if m_day:
            day = int(m_day.group(1) or m_day.group(2))
        elif 'thu hai' in q_n:
            day = 2
        elif 'thu ba' in q_n:
            day = 3
        elif 'thu tu' in q_n or 'thu bon' in q_n:
            day = 4
        elif 'thu nam' in q_n:
            day = 5
        elif 'thu sau' in q_n:
            day = 6
        elif 'thu bay' in q_n:
            day = 7
        elif 'chu nhat' in q_n or re.search(r'\bcn\b', q_n):
            day = 8
        elif 'ngay mai' in q_n or re.search(r'\b(?:sang|chieu|toi)\s+mai\b', q_n) or (re.search(r'\bmai\b', q_n) and not re.search(r'\b(?:co|thay|gv|ths|ts)\s+mai\b', q_n)):
            today_w = timezone.localtime(timezone.now()).weekday() + 2
            day = (today_w % 7) + 2 if today_w == 8 else today_w + 1
        elif 'hom nay' in q_n:
            day = timezone.localtime(timezone.now()).weekday() + 2

    # 2. Nhận diện buổi nếu chưa truyền
    if session is None:
        if re.search(r'\b(?:buoi\s+)?sang\b', q_n):
            session = "sang"
        elif re.search(r'\b(?:buoi\s+|giua\s+|nghi\s+)?trua\b', q_n):
            session = "trua"
        elif re.search(r'\b(?:buoi\s+)?chieu\b', q_n):
            session = "chieu"
        elif re.search(r'\b(?:buoi\s+)?toi\b', q_n):
            session = "toi"

    # 3. Làm sạch chuỗi trước khi tách token tìm kiếm text:
    # Bỏ hoàn toàn các từ ngữ chỉ thời gian / thứ / buổi / ý định / chức danh giảng viên
    cleaned_q = q_n
    cleaned_q = re.sub(r'\b(?:thoi\s+khoa\s+bieu|tkb)\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:lich|gio|tiet|ca)\s+(?:giang\s+)?(?:day|hoc)\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:giang\s+day|day\s+hoc|giang\s+vien|giang\s+duong)\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:thay\s+giao|co\s+giao|thac\s+si|tien\s+si|pho\s+giao\s+su|giao\s+su|cu\s+nhan|ky\s+su)\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:thu\s*[2-7]|t[2-7]|thu\s+(?:hai|ba|tu|bon|nam|sau|bay))\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:chu\s*nhat|cn|hom\s*nay|ngay\s*mai)\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:buoi\s+|giua\s+|nghi\s+)?(?:sang|trua|chieu|toi)\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:tiet\s*\d{1,2}(?:\s*(?:[,;/+&]|[-–]|den|toi|va|\s)\s*\d{1,2})*)\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:phong\s+)?(?:co\s+)?(?:thoang\s+mat|mat\s+me|oi\s+buc|bi\s+nong|mat\s+khong|nong\s+khong|thoang\s+khong)(?:\s+khong)?\b', ' ', cleaned_q)
    cleaned_q = re.sub(r'\b(?:cua|tai|vao|cho|xem|tim)\b', ' ', cleaned_q)

    INTENT_WORDS = {
        'lich', 'hoc', 'day', 'buoi', 'sang', 'trua', 'chieu', 'toi', 'lop', 'mon', 'tkb',
        'thoi', 'khoa', 'bieu', 'tiet', 'gio', 'ca', 'ngay', 'hom', 'nay', 'thu',
        'co', 'so', 'phong', 't2', 't3', 't4', 't5', 't6', 't7', 'cn',
        'thay', 'gv', 'ths', 'ts', 'pgs', 'gs', 'ks', 'cua', 'tai', 'vao', 'o'
    }
    all_tokens = [t for t in cleaned_q.split(" ") if t]
    meaningful = []
    for t in all_tokens:
        if t in INTENT_WORDS:
            continue
        # Nếu đã nhận diện day, loại bỏ chữ số ngày (2..8) để không filter vào search_text
        if day is not None and t in {'2', '3', '4', '5', '6', '7', '8'}:
            continue
        meaningful.append(t)

    search_tokens = meaningful
    if not search_tokens and not (day or session):
        return []

    qs = ClassSchedule.objects.select_related("batch", "batch__campus")
    if campus_id:
        qs = qs.filter(batch__campus_id=campus_id)

    for t in search_tokens:
        m_cohort = re.match(r"^k(\d{2})$", t)
        if m_cohort:
            c_yr = re.escape(m_cohort.group(1))
            qs = qs.filter(search_text__iregex=r"(^|[^a-z0-9])k?" + c_yr + r"_*(dh|cd)_")
            continue

        m = re.match(r"^(?:k)?(\d+)?(?:_?(?:dh|cd))?_?([a-z]+)_?(\d*)(?:_?([a-z]))?$", t)
        if m and (m.group(1) or m.group(3)):
            y, major, sec, sub = m.groups()
            major_esc = re.escape(major)
            sub_pat = (r"_*" + re.escape(sub)) if sub else r"(_*[a-z])?"
            if y:
                y_esc = re.escape(y)
                if sec:
                    sec_esc = re.escape(sec)
                    # Ràng buộc chặt chẽ Khóa + Ngành + Nhóm lớp trong CÙNG 1 mã lớp
                    # (VD: '15httt2' khớp '15_ĐH_HTTT2', '15_ĐH_HTTT2_A', '15_ĐH_HTTT1_B+ 15_ĐH_HTTT2_B',
                    #  tuyệt đối KHÔNG khớp chéo '15' từ mã môn với '13_ĐH_HTTT2' hoặc '15_ĐH_HTTT1')
                    pat = r"(^|[^a-z0-9])k?" + y_esc + r"_*(dh|cd)?_*" + major_esc + r"_*" + sec_esc + sub_pat + r"($|[^a-z0-9])"
                else:
                    pat = r"(^|[^a-z0-9])k?" + y_esc + r"_*(dh|cd)?_*" + major_esc + (
                        (r"_*" + re.escape(sub)) if sub else r"[0-9]*(_*[a-z])?"
                    ) + r"($|[^a-z0-9])"
            else:
                sec_esc = re.escape(sec)
                pat = r"(^|[^a-z0-9])(k?[0-9]+_*(dh|cd)?_*)?" + major_esc + r"_*" + sec_esc + sub_pat + r"($|[^a-z0-9])"
            qs = qs.filter(search_text__iregex=pat)
        else:
            if len(t) <= 4:
                qs = qs.filter(search_text__iregex=r'(^|[\s\.\+\-_/,;])' + re.escape(t) + r'($|[\s\.\+\-_/,;])')
            else:
                qs = qs.filter(search_text__icontains=t)

    # Lọc theo buổi nếu có
    if session == "sang":
        qs = qs.filter(start_period__lte=6)
    elif session == "chieu":
        qs = qs.filter(start_period__gte=7, start_period__lte=12)
    elif session == "toi":
        qs = qs.filter(start_period__gte=13)

    # Lọc theo thứ nếu có
    if day:
        qs = qs.filter(day_of_week=day)

    ctx = resolve_when(now=now)
    entries = list(qs[:300])

    def _entry_sort_key(e):
        l_norm = norm_text(e.lecturer)
        lecturer_match = any(t in l_norm for t in search_tokens) if search_tokens else False
        return (
            not entry_is_running(e, *ctx),
            not lecturer_match,
            e.day_of_week != ctx[1],
            e.day_of_week,
            e.start_period
        )

    entries.sort(key=_entry_sort_key)
    entries = entries[:limit]
    index = build_room_index()
    out = []
    for e in entries:
        item = entry_dict(e, ctx)
        item["name"] = f"{e.class_code} · {e.course_name}" if e.class_code else e.course_name
        loc = locate_entry(e, index)
        item["location"] = loc
        if loc.get("rooms"):
            first_r = loc["rooms"][0]
            item["campus_pk"] = first_r["campus_pk"]
            item["campus_name"] = first_r.get("campus_name") or (e.batch.campus.name if e.batch.campus_id else e.batch.campus_name)
        else:
            item["campus_name"] = e.batch.campus.name if e.batch.campus_id else e.batch.campus_name
            item["campus_pk"] = e.batch.campus_id
        out.append(item)
    return out


def occupied_room_ids(campus_id=None, day=None, time_str=None, now=None):
    """Tập room_id đang có lớp tại thời điểm chọn — dùng tô màu bản đồ."""
    ctx = resolve_when(day, time_str, now)
    date, weekday, minute = ctx
    qs = ClassSchedule.objects.filter(running_q(date, weekday, minute)).select_related("batch")
    running = [e for e in qs if entry_is_running(e, *ctx) and e.room_keys]
    index = build_room_index()
    ids = {}
    for e in running:
        loc = locate_entry(e, index)
        if loc.get("status") == "mapped":
            for r_info in loc.get("rooms", []):
                if campus_id is None or r_info["campus_pk"] == campus_id:
                    ids.setdefault(r_info["room_id"], e.course_name)
    return ids, ctx


def find_free_rooms(campus_id=None, day=None, session=None, start_period=None, end_period=None, target_date=None, building_id=None, room_type=None, now=None):
    """
    Tra cứu danh sách phòng học còn trống theo Buổi (Sáng / Chiều / Tối) hoặc theo Tiết học cụ thể.
    Liên kết động Room <-> ClassSchedule qua mã phòng chuẩn hóa room_key.
    Nhóm kết quả theo Tòa nhà -> Tầng -> Danh sách phòng trống.
    """
    ctx = resolve_when(day=day, now=now)
    date, weekday, minute = ctx
    if target_date:
        if isinstance(target_date, str):
            try:
                date = dt.datetime.strptime(target_date, "%Y-%m-%d").date()
            except ValueError:
                pass
        elif isinstance(target_date, dt.date):
            date = target_date

    def _fmt_p_span(sp, ep):
        return f"Tiết {sp}" if sp == ep else f"Tiết {sp}-{ep}"

    # Xác định khoảng tiết học
    session_label = "Cả ngày"
    if start_period is not None and end_period is not None and start_period <= 6 and end_period >= 7 and not (start_period == 1 and end_period == 12) and session not in ("trua", "buoi trua", "nghi trua"):
        session_label = f"Tiết {start_period} – {end_period}"
    elif session in ("sang", "buoi sang"):
        start_period = start_period or 1
        end_period = end_period or 6
        session_label = "Buổi Sáng (Tiết 1-6)" if (start_period == 1 and end_period == 6) else f"Buổi Sáng ({_fmt_p_span(start_period, end_period)})"
    elif session in ("trua", "buoi trua", "nghi trua"):
        start_period = start_period or 6
        end_period = end_period or 7
        session_label = "Buổi Trưa (Tiết 6-7)" if (start_period == 6 and end_period == 7) else f"Buổi Trưa ({_fmt_p_span(start_period, end_period)})"
    elif session in ("chieu", "buoi chieu"):
        start_period = start_period or 7
        end_period = end_period or 12
        session_label = "Buổi Chiều (Tiết 7-12)" if (start_period == 7 and end_period == 12) else f"Buổi Chiều ({_fmt_p_span(start_period, end_period)})"
    elif session in ("toi", "buoi toi"):
        start_period = start_period or 13
        end_period = end_period or 15
        session_label = "Buổi Tối (Tiết 13-15)" if (start_period == 13 and end_period == 15) else f"Buổi Tối ({_fmt_p_span(start_period, end_period)})"
    else:
        start_period = start_period or 1
        end_period = end_period or 12
        session_label = f"Tiết {start_period}" if start_period == end_period else f"Tiết {start_period} – {end_period}"

    # Lấy danh sách tất cả phòng học thực tế trước để kiểm tra độ phủ lịch theo từng cơ sở
    room_qs = Room.objects.select_related("floor__building__campus").order_by("floor__building__name", "floor__level", "name")
    if campus_id:
        room_qs = room_qs.filter(floor__building__campus_id=campus_id)
    if building_id:
        room_qs = room_qs.filter(floor__building_id=building_id)
    if room_type:
        if room_type == "classroom":
            room_qs = room_qs.filter(room_type__in=["classroom", "lab"])
        elif isinstance(room_type, (list, tuple, set)):
            room_qs = room_qs.filter(room_type__in=room_type)
        else:
            room_qs = room_qs.filter(room_type=room_type)

    candidate_rooms = list(room_qs)
    campus_room_keys = {}
    for r in candidate_rooms:
        cid = r.floor.building.campus_id if (r.floor and r.floor.building) else None
        campus_room_keys.setdefault(cid, set()).add(room_key(r.name))

    # 1. Ưu tiên lấy lịch học đang trong thời hạn hiệu lực thực tế (start_date <= date <= end_date)
    sched_qs = ClassSchedule.objects.filter(
        day_of_week=weekday,
        start_date__lte=date,
        end_date__gte=date,
        start_period__lte=end_period,
        end_period__gte=start_period,
    ).select_related("batch")

    active_occupied_keys = set()
    for e in sched_qs:
        if e.is_online:
            continue
        for k in _entry_expanded_keys(e):
            active_occupied_keys.add(k)

    # 2. Dự phòng thông minh theo cơ sở: nếu TKB của cơ sở đó đã qua ngày kết thúc học phần
    #    (0 phòng vật lý nào của cơ sở khớp trong tuần hiện tại), đối chiếu theo Thứ của TKB học kỳ đã nhập
    using_semester_fallback = False
    occupied_keys = set(active_occupied_keys)
    if not target_date and campus_room_keys:
        expired_campuses = [
            cid for cid, c_keys in campus_room_keys.items()
            if c_keys and not (active_occupied_keys & c_keys)
        ]
        if expired_campuses:
            sem_qs = ClassSchedule.objects.filter(
                day_of_week=weekday,
                start_period__lte=end_period,
                end_period__gte=start_period,
            ).select_related("batch")
            sem_keys = set()
            for e in sem_qs:
                if e.is_online:
                    continue
                for k in _entry_expanded_keys(e):
                    sem_keys.add(k)
            for cid in expired_campuses:
                matched_sem = sem_keys & campus_room_keys[cid]
                if matched_sem:
                    occupied_keys.update(matched_sem)
                    using_semester_fallback = True

    free_rooms_list = []
    buildings_dict = {}

    for r in candidate_rooms:
        k = room_key(r.name)
        if k in occupied_keys:
            continue
        fl = r.floor
        bld = fl.building if fl else None
        campus = bld.campus if bld else None

        r_item = {
            "room_id": r.pk,
            "name": r.name,
            "room_type": r.room_type,
            "room_type_label": ROOM_TYPE_LABELS.get(r.room_type, r.room_type),
            "floor_id": fl.pk if fl else None,
            "floor_name": fl.name if fl else "",
            "level": fl.level if fl else 1,
            "building_id": bld.pk if bld else None,
            "building_name": bld.name if bld else "",
            "campus_pk": campus.pk if campus else None,
            "campus_name": campus.name if campus else "",
            "lat": r.geom.y if r.geom else None,
            "lng": r.geom.x if r.geom else None,
        }
        free_rooms_list.append(r_item)

        if bld:
            b_entry = buildings_dict.setdefault(bld.pk, {
                "building_id": bld.pk,
                "building_name": bld.name,
                "campus_pk": campus.pk if campus else None,
                "campus_name": campus.name if campus else "",
                "floors": {}
            })
            f_entry = b_entry["floors"].setdefault(fl.pk, {
                "floor_id": fl.pk,
                "floor_name": fl.name,
                "level": fl.level,
                "rooms": []
            })
            f_entry["rooms"].append(r_item)

    buildings_tree = []
    for b_id, b_info in buildings_dict.items():
        floors_list = list(b_info["floors"].values())
        floors_list.sort(key=lambda x: x["level"])
        buildings_tree.append({
            "building_id": b_info["building_id"],
            "building_name": b_info["building_name"],
            "campus_pk": b_info["campus_pk"],
            "campus_name": b_info["campus_name"],
            "floors": floors_list,
            "total_free": sum(len(f["rooms"]) for f in floors_list),
        })

    return {
        "campus_id": campus_id,
        "day": weekday,
        "day_label": DAY_LABELS.get(weekday, f"Thứ {weekday}"),
        "date": date.strftime("%d/%m/%Y"),
        "session": session,
        "session_label": session_label,
        "start_period": start_period,
        "end_period": end_period,
        "time_range": time_range_label(start_period, end_period),
        "using_semester_fallback": using_semester_fallback,
        "total_free": len(free_rooms_list),
        "free_rooms": free_rooms_list,
        "buildings": buildings_tree,
    }


def get_rooms_schedule_map(
    campus_id=None, day=None, session=None, start_period=None, end_period=None,
    target_hour=None, now=None
):
    """
    Trả về bản đồ {room_id: [entry_dict, ...]} của các phòng đang có lịch học vào (Thứ, Buổi/Giờ/Tiết).
    Dùng để gắn trạng thái 'Đang có lớp' / 'Trống lịch' khi người dùng tìm phòng nóng/mát kèm Thứ cụ thể
    (VD: 'phòng học nóng vào lúc 3g00 chiều thứ 2', 'phòng học nóng vào buổi chiều thứ 4').
    """
    occ = find_occupied_classes_with_rooms(
        campus_id=campus_id,
        day=day,
        session=session,
        start_period=start_period,
        end_period=end_period,
        target_hour=target_hour,
        now=now,
    )
    by_room = {}
    for item in occ.get("items", []):
        rid = item["room"].pk
        by_room.setdefault(rid, []).append(item["entry_dict"])
    return {
        "day": occ["day"],
        "day_label": occ["day_label"],
        "using_semester_fallback": occ["using_semester_fallback"],
        "by_room": by_room,
    }


def period_midpoint_hour(start_p, end_p=None):
    """Tính giờ thực tế giữa ca học (dạng float, VD: tiết 7-9 -> 13.75 tức 13h45) phục vụ dự báo vi khí hậu."""
    sp = max(1, min(12, int(start_p or 1)))
    ep = max(sp, min(12, int(end_p or sp)))
    mid_min = (period_start_min(sp) + period_end_min(ep)) / 2.0
    return round(mid_min / 60.0, 2)


def hour_to_period_range(target_hour):
    """Ánh xạ một giờ cụ thể (VD: 13.5 cho 13h30) sang các tiết học diễn ra quanh giờ đó."""
    if target_hour is None:
        return None, None
    m = float(target_hour) * 60.0
    matched = [p for p in range(1, 13) if period_start_min(p) - 15 <= m <= period_end_min(p) + 15]
    if matched:
        return min(matched), max(matched)
    if m < period_start_min(1):
        return 1, 3
    if period_end_min(6) < m < period_start_min(7):
        return 6, 7
    return 10, 12


def find_occupied_classes_with_rooms(
    campus_id=None, day=None, session=None, start_period=None, end_period=None,
    target_hour=None, building_id=None, room_type=None, now=None
):
    """
    Tìm các lớp ĐANG HỌC / CÓ LỊCH HỌC gắn với phòng vật lý trên bản đồ trong khung thời gian chỉ định.
    Phục vụ truy vấn giao thoa Thời khóa biểu × Vi khí hậu (VD: 'lớp đang học ở phòng nóng',
    'phòng có tiết chiều nay bị oi bức', 'lớp học cần bật điều hòa lúc 13h').
    """
    ctx = resolve_when(day=day, now=now)
    date, weekday, minute = ctx

    if start_period is None and end_period is None:
        if target_hour is not None:
            start_period, end_period = hour_to_period_range(target_hour)
        elif session in ("sang", "buoi sang"):
            start_period, end_period = 1, 6
        elif session in ("trua", "buoi trua", "nghi trua"):
            start_period, end_period = 6, 7
        elif session in ("chieu", "buoi chieu"):
            start_period, end_period = 7, 12
        else:
            start_period, end_period = 1, 12

    start_period = max(1, min(12, int(start_period or 1)))
    end_period = max(start_period, min(12, int(end_period or 12)))

    active_qs = ClassSchedule.objects.filter(
        day_of_week=weekday,
        start_date__lte=date,
        end_date__gte=date,
        start_period__lte=end_period,
        end_period__gte=start_period,
    ).select_related("batch", "batch__campus")

    def _collect_mapped(qs):
        r_ids = set()
        pairs = []
        for e in qs:
            if e.is_online:
                continue
            loc = locate_entry(e, index)
            if loc.get("status") != "mapped":
                continue
            for r_info in loc.get("rooms", []):
                if campus_id and r_info.get("campus_pk") != campus_id:
                    continue
                if building_id and r_info.get("building_id") != building_id:
                    continue
                r_ids.add(r_info["room_id"])
                pairs.append((e, r_info))
        return r_ids, pairs

    index = build_room_index()
    using_semester_fallback = False
    room_ids_needed, mapped_pairs = _collect_mapped(active_qs)

    if not mapped_pairs:
        # Ngoài khung ngày học trực tiếp (hoặc tuần đó chỉ còn lớp online): đối chiếu theo Thứ trong TKB học kỳ đã nhập
        sem_qs = ClassSchedule.objects.filter(
            day_of_week=weekday,
            start_period__lte=end_period,
            end_period__gte=start_period,
        ).select_related("batch", "batch__campus")
        room_ids_needed, mapped_pairs = _collect_mapped(sem_qs)
        if mapped_pairs:
            using_semester_fallback = True

    rooms_by_id = {
        r.pk: r
        for r in Room.objects.filter(pk__in=room_ids_needed).select_related("floor__building__campus")
    }

    items = []
    for e, r_info in mapped_pairs:
        room_obj = rooms_by_id.get(r_info["room_id"])
        if not room_obj:
            continue
        if room_type:
            if room_type == "classroom" and room_obj.room_type not in ("classroom", "lab"):
                continue
            elif room_type != "classroom" and room_obj.room_type != room_type:
                continue
        eval_h = target_hour if target_hour is not None else period_midpoint_hour(e.start_period, e.end_period)
        items.append({
            "entry": e,
            "entry_dict": entry_dict(e, ctx),
            "room": room_obj,
            "room_info": r_info,
            "eval_hour": eval_h,
        })

    return {
        "day": weekday,
        "day_label": DAY_LABELS.get(weekday, f"Thứ {weekday}"),
        "date": date.strftime("%d/%m/%Y"),
        "start_period": start_period,
        "end_period": end_period,
        "using_semester_fallback": using_semester_fallback,
        "items": items,
    }


