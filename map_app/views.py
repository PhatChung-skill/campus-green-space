import json
import mimetypes
import re
import unicodedata

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.gis.db.models import PointField
from django.contrib.gis.db.models.functions import ClosestPoint, Distance, Transform
from django.core.exceptions import ValidationError
from django.core.serializers import serialize
from django.db.models import Prefetch, Q, Value
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET

from .forms import PersonalPasswordChangeForm
from .models import (
    Building, Campus, ClassSchedule, FeedbackMessage, FeedbackReaction, FeedbackThread,
    Floor, GreenArea, HomepageBlock, HomepageFeatureGroup, ParkingArea, Room,
    ScheduleImport, Tree,
)
from . import schedule as _sched
from .permissions import can_access_portal, user_has_perm


def homepage_view(request):
    blocks = HomepageBlock.objects.filter(is_active=True)
    active_features = HomepageBlock.objects.filter(kind=HomepageBlock.Kind.FEATURE, is_active=True).order_by("sort_order", "pk")
    feature_groups = [
        {"group": group, "features": group.active_blocks}
        for group in HomepageFeatureGroup.objects.filter(
            is_active=True,
            blocks__kind=HomepageBlock.Kind.FEATURE,
            blocks__is_active=True,
        ).distinct().order_by("sort_order", "pk").prefetch_related(
            Prefetch("blocks", queryset=active_features, to_attr="active_blocks")
        )
    ]
    return render(
        request,
        "map_app/homepage.html",
        {
            "hero": blocks.filter(kind=HomepageBlock.Kind.HERO).first(),
            "intro": blocks.filter(kind=HomepageBlock.Kind.INTRO).first(),
            "feature_groups": feature_groups,
            "footer": blocks.filter(kind=HomepageBlock.Kind.FOOTER).first(),
        },
    )


def _feedback_message_json(message, user):
    totals = {}
    reacted = set()
    for reaction in message.reactions.all():
        totals[reaction.emoji] = totals.get(reaction.emoji, 0) + 1
        if reaction.user_id == user.pk:
            reacted.add(reaction.emoji)
    reply_data = None
    if message.reply_to_id and message.reply_to:
        if message.reply_to.sender_id == user.pk:
            reply_sender = "Bạn"
        elif message.reply_to.is_staff_reply:
            reply_sender = message.reply_to.sender_name or "Nhân viên hỗ trợ"
        else:
            reply_sender = message.reply_to.sender_name or "Khách"
        reply_data = {
            "id": message.reply_to.pk,
            "sender": reply_sender,
            "body": message.reply_to.snippet,
            "has_image": bool(message.reply_to.image),
        }
    return {
        "id": message.pk,
        "sender": message.sender_name,
        "is_staff": message.is_staff_reply,
        "body": message.body,
        "image": reverse("feedback_image", args=[message.pk]) if message.image else "",
        "created_at": timezone.localtime(message.created_at).strftime("%I:%M %p · %d/%m/%Y"),
        "reactions": [
            {"emoji": emoji, "count": totals.get(emoji, 0), "reacted": emoji in reacted}
            for emoji in FeedbackReaction.Emoji.values
        ],
        "reply_to": reply_data,
    }


@login_required
def feedback_api(request):
    if can_access_portal(request.user):
        return JsonResponse({"detail": "Kênh gửi góp ý dành cho tài khoản khách."}, status=403)
    thread = FeedbackThread.objects.filter(user=request.user).first()
    if request.method == "GET":
        return JsonResponse({
            "messages": [_feedback_message_json(item, request.user) for item in thread.messages.prefetch_related("reactions").select_related("reply_to").all()] if thread else [],
            "category": thread.category if thread else FeedbackThread.Category.FEEDBACK,
            "has_unread": bool(thread and thread.user_read_at is None),
        })
    if request.method != "POST":
        return JsonResponse({"detail": "Phương thức không được hỗ trợ."}, status=405)

    if request.POST.get("action") == "mark_read":
        if thread and thread.user_read_at is None:
            thread.user_read_at = timezone.now()
            thread.save(update_fields=["user_read_at"])
        return JsonResponse({"ok": True})

    if request.POST.get("action") == "react":
        if not thread:
            return JsonResponse({"detail": "Chưa có hội thoại để thả cảm xúc."}, status=404)
        emoji = request.POST.get("emoji", "")
        if emoji not in FeedbackReaction.Emoji.values:
            return JsonResponse({"detail": "Emoji không hợp lệ."}, status=422)
        try:
            message_id = int(request.POST.get("message_id", ""))
        except (TypeError, ValueError):
            return JsonResponse({"detail": "Tin nhắn không hợp lệ."}, status=422)
        message = get_object_or_404(thread.messages.prefetch_related("reactions"), pk=message_id)
        reaction, created = FeedbackReaction.objects.get_or_create(message=message, user=request.user, emoji=emoji)
        if not created:
            reaction.delete()
        thread.user_read_at = timezone.now()
        thread.save(update_fields=["user_read_at"])
        message = thread.messages.prefetch_related("reactions").select_related("reply_to").get(pk=message.pk)
        return JsonResponse({"message": _feedback_message_json(message, request.user)})

    body = request.POST.get("body", "").strip()
    image = request.FILES.get("image")
    category = request.POST.get("category", FeedbackThread.Category.FEEDBACK)
    if len(body) > 3000:
        return JsonResponse({"detail": "Nội dung tối đa 3.000 ký tự."}, status=422)
    if not body and not image:
        return JsonResponse({"detail": "Hãy nhập nội dung hoặc đính kèm hình ảnh."}, status=422)
    if image and image.size > 5 * 1024 * 1024:
        return JsonResponse({"detail": "Hình ảnh tối đa 5 MB."}, status=422)
    if not thread and category not in FeedbackThread.Category.values:
        return JsonResponse({"detail": "Loại góp ý không hợp lệ."}, status=422)
    try:
        if image:
            FeedbackMessage._meta.get_field("image").clean(image, None)
    except ValidationError:
        return JsonResponse({"detail": "Tệp gửi lên không hợp lệ. Hãy dùng hình PNG, JPG hoặc WEBP."}, status=422)
    if not thread:
        thread = FeedbackThread.objects.create(
            user=request.user,
            username_snapshot=(request.user.get_full_name() or request.user.get_username())[:150],
            category=category,
        )
    reply_to = None
    reply_to_id = request.POST.get("reply_to")
    if reply_to_id:
        try:
            reply_to = thread.messages.filter(pk=int(reply_to_id)).first()
        except (TypeError, ValueError):
            reply_to = None

    message = FeedbackMessage(
        thread=thread,
        sender=request.user,
        sender_name=(request.user.get_full_name() or request.user.get_username())[:150],
        reply_to=reply_to,
        body=body,
        image=image or "",
    )
    try:
        message.full_clean()
        message.save()
    except ValidationError:
        return JsonResponse({"detail": "Tệp gửi lên không hợp lệ. Hãy dùng hình PNG, JPG hoặc WEBP."}, status=422)
    thread.staff_read_at = None
    thread.user_read_at = timezone.now()
    thread.save(update_fields=["staff_read_at", "user_read_at", "updated_at"])
    message = FeedbackMessage.objects.prefetch_related("reactions").select_related("reply_to").get(pk=message.pk)
    return JsonResponse({"message": _feedback_message_json(message, request.user)}, status=201)


@login_required
@require_GET
def feedback_image(request, pk):
    message = get_object_or_404(FeedbackMessage.objects.select_related("thread"), pk=pk)
    allowed_as_staff = can_access_portal(request.user) and user_has_perm(request.user, "manage", "feedback")
    if message.thread.user_id != request.user.pk and not allowed_as_staff:
        raise Http404
    if not message.image:
        raise Http404
    try:
        image_file = message.image.open("rb")
    except FileNotFoundError:
        raise Http404
    content_type = mimetypes.guess_type(message.image.name)[0] or "application/octet-stream"
    return FileResponse(image_file, content_type=content_type)


@login_required
def account_view(request):
    profile = getattr(request.user, "profile", None)
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    password_form = PersonalPasswordChangeForm(
        request.user,
        data=request.POST if request.method == "POST" else None,
    )
    if request.method == "POST":
        if password_form.is_valid():
            user = password_form.save()
            update_session_auth_hash(request, user)
            if is_ajax:
                return JsonResponse({"ok": True, "message": "Đổi mật khẩu thành công."})
            messages.success(request, "Đổi mật khẩu thành công.")
            return redirect("account")
        if is_ajax:
            return JsonResponse(
                {
                    "ok": False,
                    "errors": {
                        field: [str(error) for error in errors]
                        for field, errors in password_form.errors.items()
                    },
                },
                status=422,
            )
    return render(
        request,
        "map_app/account.html",
        {"profile": profile, "password_form": password_form},
    )


@ensure_csrf_cookie
def map_view(request):
    # Tính số thứ tự cơ sở theo thứ tự tên (thay vì dùng PK tự tăng)
    campus_qs = list(Campus.objects.order_by("name"))
    campus_order_map = {c.pk: idx + 1 for idx, c in enumerate(campus_qs)}

    campuses_geojson_data = json.loads(serialize(
        "geojson", campus_qs, geometry_field="geom",
        fields=["pk", "name", "image_1", "image_2", "image_3"],
    ))
    # Gắn thêm campus_order vào properties
    for feat in campuses_geojson_data.get("features", []):
        pk = feat.get("id") or feat["properties"].get("pk")
        feat["properties"]["campus_order"] = campus_order_map.get(pk, "")

    context = {
        "campuses_geojson": json.dumps(campuses_geojson_data),
        "buildings_geojson": serialize(
            "geojson",
            Building.objects.select_related("campus").all(),
            geometry_field="geom",
            fields=["name", "campus", "image_1", "image_2", "image_3"],
        ),
        "parkings_geojson": serialize(
            "geojson",
            ParkingArea.objects.select_related("campus").all(),
            geometry_field="geom",
            fields=["name", "capacity", "description", "campus", "image_1", "image_2", "image_3"],
        ),
        "greens_geojson": serialize(
            "geojson",
            GreenArea.objects.select_related("campus").all(),
            geometry_field="geom",
            fields=["name", "type", "description", "campus", "image_1", "image_2", "image_3"],
        ),
        "trees_geojson": serialize(
            "geojson",
            Tree.objects.select_related("campus").all(),
            geometry_field="geom",
            fields=["species", "health_status", "description", "campus", "image_1", "image_2", "image_3"],
        ),
        # Tầng & Phòng không tải trước — được tải theo yêu cầu qua API
    }
    return render(request, "map_app/map.html", context)


def floors_by_building(request, building_id):
    """Trả về GeoJSON tất cả tầng của một tòa nhà (public API)."""
    qs = Floor.objects.filter(building_id=building_id).select_related("building").order_by("level")
    data = json.loads(
        serialize("geojson", qs, geometry_field="geom",
                  fields=["name", "level", "building", "blueprint_url"])
    )
    # Bổ sung building_name vào properties để hiển thị
    for feat in data.get("features", []):
        feat["properties"]["building_pk"] = building_id
    return JsonResponse(data)


def rooms_by_floor(request, floor_id):
    """Trả về GeoJSON tất cả phòng của một tầng (public API)."""
    qs = Room.objects.filter(floor_id=floor_id).select_related("floor__building")
    data = json.loads(
        serialize("geojson", qs, geometry_field="geom",
                  fields=["name", "room_type", "description", "floor", "image_1", "image_2", "image_3"])
    )
    return JsonResponse(data)



# ─────────────────────────────────────────────────────────────────
# SMART SEARCH ENGINE — hỗ trợ tìm kiếm kết hợp đa trường
# Ví dụ: "WC tầng 1 cơ sở Lê Văn Sỹ", "phòng học A101 cơ sở 2"
# ─────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────
# SMART SEARCH ENGINE — Hỗ trợ tìm kiếm kết hợp đa trường
# Không phụ thuộc thứ tự từ khoá: "A103 Lê Văn Sỹ" == "Lê Văn Sỹ A103"
# ─────────────────────────────────────────────────────────────────

ROOM_TYPE_KEYWORDS = [
    ("nha ve sinh", "wc"), ("ve sinh", "wc"), ("nha cau", "wc"), ("restroom", "wc"), ("toilet", "wc"), ("wc", "wc"),
    ("phong hoc", "classroom"), ("lop hoc", "classroom"), ("giang duong", "classroom"), ("classroom", "classroom"),
    ("thuc hanh", "lab"), ("phong may", "lab"), ("phong thi nghiem", "lab"), ("thi nghiem", "lab"), ("lab", "lab"),
    ("van phong", "office"), ("phong giang vien", "office"), ("phong khoa", "office"), ("phong ban", "office"), ("hanh chinh", "office"), ("office", "office"),
]

GREEN_TYPE_KEYWORDS = [
    ("tham co", "grass"), ("bai co", "grass"), ("co xanh", "grass"), ("grass", "grass"),
    ("vuon hoa", "garden"), ("cay canh", "garden"), ("tieu canh", "garden"), ("garden", "garden"),
]

STOP_WORDS = {
    'phong', 'toa', 'bai', 'xe', 'cay', 'khu', 'tang', 'co', 'so',
    'va', 'la', 'cac', 'cua', 'trong', 'cho', 'duoc', 'o', 'tai', 'nhu', 'thuoc'
}


def _normalize(text):
    """Chuẩn hoá chuỗi tiếng Việt: chữ thường, không dấu để so khớp không phụ thuộc dấu."""
    if not text:
        return ""
    text = unicodedata.normalize('NFD', str(text))
    text = ''.join(c for c in text if unicodedata.category(c) != 'Mn')
    text = text.replace('đ', 'd').replace('Đ', 'd')
    return re.sub(r'\s+', ' ', text).strip().lower()


def _detect_level_from_str(s):
    """Tìm số tầng trong chuỗi. VD: 'tang 1', 'tầng 2', 'tang tret' → 1, 2, 1."""
    m = re.search(r'\bt[aâă]ng\s*(\d+)', s)
    if m:
        return int(m.group(1))
    if re.search(r'\bt[aâă]ng\s+tr[eêệ]t\b', s):
        return 1
    return None


def match_entity(query_text, query_words, name_norm, desc_norm=""):
    """
    So khớp văn bản đối tượng theo nguyên từ / tiền tố / chuỗi con:
    - 2500: Khớp chính xác 100%
    - 2200: Khớp nguyên cụm từ hoàn chỉnh (có ranh giới từ 2 đầu)
    - 2000: Khớp tiền tố từ (bắt đầu tại ranh giới từ, vd: 'a20' khớp 'a201', 'a202')
    - 1800: Khớp chuỗi số/mã hiệu nằm trong tên (vd: '20' trong 'a201', '103' trong 'a103')
    - 1600: Tất cả các từ đều có trong tên (hoặc là tiền tố của từ trong tên)
    - 1400: Cụm từ là chuỗi con trong tên
    - 1100: Có từ quan trọng trong tên
    - 600-700: Khớp trong mô tả
    """
    if not query_text:
        return 0

    name_words = set(name_norm.split())

    # 1. Khớp chính xác 100%
    if name_norm == query_text:
        return 2500

    # 2. Khớp cụm từ hoàn chỉnh (có ranh giới từ 2 đầu)
    pattern_full = r'(?<!\w)' + re.escape(query_text) + r'(?!\w)'
    if re.search(pattern_full, name_norm):
        return 2200

    # 3. Khớp tiền tố từ (bắt đầu tại ranh giới từ, vd: 'a20' khớp 'a201', 'a202')
    pattern_prefix = r'(?<!\w)' + re.escape(query_text)
    if re.search(pattern_prefix, name_norm):
        return 2000

    # 4. Khớp chuỗi số/mã hiệu nằm trong tên (vd: '20' trong 'a201', '103' trong 'a103')
    if any(c.isdigit() for c in query_text) and query_text in name_norm:
        return 1800

    # 5. Tất cả các từ đều có trong tên (hoặc là tiền tố của từ trong tên)
    if query_words and len(query_words) > 1:
        all_words_matched = True
        for w in query_words:
            if not any(nw.startswith(w) for nw in name_words):
                all_words_matched = False
                break
        if all_words_matched:
            return 1600

    # 6. Chuỗi con thông thường (>= 2 ký tự, không phải stop word)
    if query_text in name_norm and len(query_text) >= 2 and query_text not in STOP_WORDS:
        return 1400

    # 7. Có từ quan trọng trong tên (>= 2 ký tự, không phải stop word)
    matched = [w for w in query_words if any(nw.startswith(w) for nw in name_words) and w not in STOP_WORDS and len(w) >= 2]
    if matched:
        return 1000 + len(matched) * 100

    # 8. So khớp mô tả
    if desc_norm:
        if re.search(pattern_full, desc_norm) or re.search(pattern_prefix, desc_norm):
            return 700
        desc_words = set(desc_norm.split())
        if query_words and len(query_words) > 1 and query_words.issubset(desc_words):
            return 600
        matched_desc = [w for w in query_words if w in desc_words and w not in STOP_WORDS and len(w) >= 3]
        if matched_desc:
            return 400 + len(matched_desc) * 100

    return 0


def map_search(request):
    """
    Smart Search API — Tìm kiếm kết hợp thông minh & So khớp bộ lọc không gian:
    - Bất kể thứ tự từ khóa: 'A103 Lê Văn Sỹ' == 'Lê Văn Sỹ A103'.
    - Lọc chặt chẽ theo Cơ sở (active_campus = matched_campus or selected_campus).
    - Cụm tán cây bóng mát liên hoàn (Shade Canopy Clusters) qua PostGIS ST_ClusterDBSCAN.
    - Phân tích mật độ phủ xanh khoa học (Cao / Trung bình / Thấp) theo cơ sở chọn.
    - Tìm phòng trống theo buổi / thứ / tầng.
    - Dự báo vi khí hậu & phòng học thoáng mát, đủ ánh sáng tự nhiên.
    - Cảnh báo cây cần chăm sóc / vị trí nắng nóng hấp thụ nhiệt.
    - Sắp xếp kết quả liên quan nhất lên đầu tiên.
    """
    q = request.GET.get("q", "").strip()
    if len(q) < 2:
        return JsonResponse({"results": [], "hint": ""})

    # Lấy cơ sở đang chọn từ dropdown (nếu có)
    campus_id_param = request.GET.get("campus_id")
    selected_campus = None
    if campus_id_param:
        try:
            selected_campus = Campus.objects.get(pk=campus_id_param)
        except (Campus.DoesNotExist, ValueError):
            pass

    q_norm = _normalize(q)
    HEALTH = {"good": "✅ Phát triển tốt", "needs_care": "⚠️ Cần chăm sóc"}
    ROOM_TYPE_LABELS = {
        "classroom": "📚 Phòng học", "lab": "🔬 Thực hành / Lab",
        "wc": "🚻 Nhà vệ sinh", "office": "💼 Văn phòng",
    }
    GREEN_LABELS = {"grass": "🌿 Thảm cỏ", "garden": "🌸 Vườn hoa / Cây cảnh"}

    # ── 1. NHẬN DIỆN CƠ SỞ (CAMPUS) TỪ DATABASE ──
    all_campuses = list(Campus.objects.all())
    matched_campus = None
    for c in sorted(all_campuses, key=lambda x: len(x.name), reverse=True):
        c_norm = _normalize(c.name)
        if c_norm and (re.search(r'(?<!\w)' + re.escape(c_norm) + r'(?!\w)', q_norm) or f"co so {c_norm}" in q_norm):
            matched_campus = c
            break

    # Cơ sở hoạt động: ưu tiên cơ sở gõ trong từ khóa, nếu không có thì lấy cơ sở đang chọn trên dropdown
    active_campus = matched_campus or selected_campus

    # ── 2. NHẬN DIỆN TÒA NHÀ (BUILDING) TỪ DATABASE ──
    bld_qs = Building.objects.filter(campus=active_campus) if active_campus else Building.objects.all()
    all_buildings = list(bld_qs.select_related("campus"))
    matched_building = None
    for b in sorted(all_buildings, key=lambda x: len(x.name), reverse=True):
        b_norm = _normalize(b.name)
        if b_norm and re.search(r'(?<!\w)' + re.escape(b_norm) + r'(?!\w)', q_norm):
            matched_building = b
            break

    # ── 3. NHẬN DIỆN TẦNG, LOẠI PHÒNG, LOẠI MẢNG XANH ──
    detected_level = _detect_level_from_str(q_norm)

    detected_room_type = None
    matched_room_kw = None
    for kw, code in ROOM_TYPE_KEYWORDS:
        kw_norm = _normalize(kw)
        if re.search(r'(?<!\w)' + re.escape(kw_norm) + r'(?!\w)', q_norm):
            detected_room_type = code
            matched_room_kw = kw_norm
            break

    detected_green_type = None
    matched_green_kw = None
    for kw, code in GREEN_TYPE_KEYWORDS:
        kw_norm = _normalize(kw)
        if re.search(r'(?<!\w)' + re.escape(kw_norm) + r'(?!\w)', q_norm):
            detected_green_type = code
            matched_green_kw = kw_norm
            break

    # ── 4. TRÍCH XUẤT TỪ KHÓA TÌM KIẾM & PHÂN TÍCH Ý ĐỊNH NGƯỜI DÙNG ──
    # Nhận diện buổi trong ngày (sáng / trưa / chiều / tối) — tránh nhầm 'ánh sáng'/'đủ sáng'/'chiếu sáng' với buổi sáng/chiều
    detected_session = None
    if re.search(r'(?<!anh\s)(?<!du\s)(?<!thieu\s)(?<!do\s)(?<!chieu\s)\b(?:buoi\s+|ca\s+)?sang(?!\s+sua)\b', q_norm):
        detected_session = "sang"
    elif re.search(r'\b(?:buoi\s+|giua\s+|nghi\s+|ca\s+)?trua\b', q_norm):
        detected_session = "trua"
    elif re.search(r'\b(?:buoi\s+|ca\s+)?chieu(?!\s+sang)\b', q_norm):
        detected_session = "chieu"
    elif re.search(r'(?<!phong\s)(?<!troi\s)\b(?:buoi\s+|ca\s+)?toi\b', q_norm):
        detected_session = "toi"

    # Nhận diện khung giờ: "10 giờ", "10h30", "10:00", "2 giờ chiều", "2h rưỡi chiều", "1h trưa", "7h tối"
    target_hour = None
    target_hour_label = None
    m_h = re.search(
        r'(?:(?:vao|luc|tam|khoang)\s+)?(\d{1,2})(?:[h:g](\d{1,2})|\s*(?:gio|h|g)(?:\s*(\d{1,2}))?)(\s*ruoi)?(?:\s*(sang|trua|chieu|toi))?\b',
        q_norm,
    )
    if m_h:
        h_val = int(m_h.group(1))
        min_str = m_h.group(2) or m_h.group(3)
        min_val = int(min_str) if min_str is not None else (30 if m_h.group(4) else 0)
        meridiem = (m_h.group(5) or detected_session or "").strip()
        if meridiem == "chieu" and 1 <= h_val <= 11:
            h_val += 12
        elif meridiem == "toi" and 5 <= h_val <= 11:
            h_val += 12
        elif meridiem == "trua" and 1 <= h_val <= 3:
            h_val += 12
        if 0 <= h_val <= 23 and 0 <= min_val <= 59:
            target_hour = h_val + min_val / 60.0
            target_hour_label = f"{h_val:02d}:{min_val:02d}"

    # Nhận diện tiết học / ca học đại học: "tiết 1,2,3", "tiết 7, 8, 9", "tiết 7", "tiết 7-9", "tiết 4 đến 6", "ca 1..4"
    detected_start_period = None
    detected_end_period = None
    m_per = re.search(
        r'\btiet\s*(\d{1,2}(?:\s*(?:[,;/+&]|[-–]|den|toi|va)\s*\d{1,2}|\s+\d{1,2}(?!\s*(?:h|g|gio|do|°|m)\b))*)\b',
        q_norm,
    )
    if m_per:
        p_nums = [int(x) for x in re.findall(r'\d{1,2}', m_per.group(1)) if 1 <= int(x) <= 15]
        if p_nums:
            detected_start_period, detected_end_period = min(p_nums), max(p_nums)
    else:
        m_ca = re.search(r'\bca\s*([1-4])\b', q_norm)
        if m_ca:
            ca_idx = int(m_ca.group(1))
            detected_start_period = (ca_idx - 1) * 3 + 1
            detected_end_period = ca_idx * 3

    period_eval_hour = None
    if detected_start_period is not None and detected_start_period <= 12:
        period_eval_hour = _sched.period_midpoint_hour(detected_start_period, min(12, detected_end_period))
        if detected_session is None:
            if detected_end_period <= 6:
                detected_session = "sang"
            elif detected_start_period >= 7 and detected_end_period <= 12:
                detected_session = "chieu"

    def _resolve_climate_hour(default_daytime=10.0, prefer_peak_heat=False):
        """Quy đổi thống nhất Giờ cụ thể -> Tiết học -> Buổi -> Giờ thực tế hiện tại."""
        if target_hour is not None:
            return target_hour
        if period_eval_hour is not None:
            return period_eval_hour
        if detected_session == "sang":
            return 9.5
        if detected_session == "trua":
            return 12.5
        if detected_session == "chieu":
            return 14.0
        if detected_session == "toi":
            return 18.5
        now_local = timezone.localtime(timezone.now())
        now_h = now_local.hour + now_local.minute / 60.0
        if prefer_peak_heat:
            return now_h if 9.5 <= now_h <= 16.5 else 13.5
        return now_h if 7.0 <= now_h <= 17.5 else default_daytime

    # Nhận diện thứ / ngày
    detected_day = None
    m_day = re.search(r'\b(?:thu\s*([2-7])|t([2-7]))\b', q_norm)
    if m_day:
        detected_day = int(m_day.group(1) or m_day.group(2))
    elif 'thu hai' in q_norm:
        detected_day = 2
    elif 'thu ba' in q_norm:
        detected_day = 3
    elif 'thu tu' in q_norm or 'thu bon' in q_norm:
        detected_day = 4
    elif 'thu nam' in q_norm:
        detected_day = 5
    elif 'thu sau' in q_norm:
        detected_day = 6
    elif 'thu bay' in q_norm:
        detected_day = 7
    elif 'chu nhat' in q_norm or re.search(r'\bcn\b', q_norm):
        detected_day = 8
    elif 'ngay mai' in q_norm or re.search(r'\b(?:sang|trua|chieu|toi)\s+mai\b', q_norm) or (re.search(r'\bmai\b', q_norm) and not re.search(r'\b(?:co|thay|gv|ths|ts)\s+mai\b', q_norm)):
        today_w = timezone.localtime(timezone.now()).weekday() + 2
        detected_day = (today_w % 7) + 2 if today_w == 8 else today_w + 1
    elif 'hom nay' in q_norm or 'chieu nay' in q_norm or 'sang nay' in q_norm or 'trua nay' in q_norm or 'toi nay' in q_norm:
        detected_day = timezone.localtime(timezone.now()).weekday() + 2

    # Nhận diện khoảng tầng tương đối ("tầng thấp", "tầng cao") & ngưỡng nhiệt độ định lượng ("dưới 29 độ", "trên 32 độ")
    detected_level_mode = None
    if detected_level is None:
        if any(k in q_norm for k in ['tang thap', 'cac tang thap', 'tang duoi']):
            detected_level_mode = "low"
        elif any(k in q_norm for k in ['tang cao', 'cac tang cao', 'tang tren', 'tang ap mai']):
            detected_level_mode = "high"

    temp_max = None
    temp_min = None
    m_tmax = re.search(r'(?:nhiet\s+do\s+)?(?:duoi|nho\s+hon|thap\s+hon|<=|<)\s*(\d{2}(?:\.\d+)?)\s*(?:do|°c|c\b)?', q_norm)
    if m_tmax:
        v = float(m_tmax.group(1))
        if 15.0 <= v <= 45.0:
            temp_max = v
    m_tmin = re.search(r'(?:nhiet\s+do\s+)?(?:tren|lon\s+hon|cao\s+hon|>=|>)\s*(\d{2}(?:\.\d+)?)\s*(?:do|°c|c\b)?', q_norm)
    if m_tmin:
        v = float(m_tmin.group(1))
        if 15.0 <= v <= 45.0:
            temp_min = v

    # Nhận diện từ khóa cực trị / giới hạn Top-K ("mát nhất", "nóng nhất", "râm nhất", "top 5")
    top_k_limit = None
    m_top = re.search(r'\btop\s*(\d{1,2})\b', q_norm)
    if m_top:
        top_k_limit = max(1, min(25, int(m_top.group(1))))
    elif any(k in q_norm for k in [
        'mat nhat', 'thoang mat nhat', 'de chiu nhat', 'nong nhat', 'oi buc nhat',
        'ram nhat', 'ram mat nhat', 'nhieu bong mat nhat', 'xa mang xanh nhat', 'gan mang xanh nhat',
        'xa cay xanh nhat', 'it cay xanh nhat'
    ]):
        top_k_limit = 5

    # Xử lý phủ định ngữ nghĩa tiếng Việt (tránh bắt nhầm 'không nóng' thành 'nóng', 'không đủ sáng' thành 'đủ sáng')
    has_negated_heat = bool(re.search(
        r'\b(?:khong|chua|it|do|tranh|ne)\s+(?:bi\s+|co\s+)?(?:nong|oi|oi\s+buc|ham|nang|nang\s+chieu|nang\s+gat|hap\s+thu\s+nhiet)\b',
        q_norm,
    ))
    has_negated_cool = bool(re.search(
        r'\b(?:khong|kem|chua|thieu)\s+(?:duoc\s+|co\s+)?(?:mat|thoang|thong\s+thoang|de\s+chiu|gio)\b',
        q_norm,
    ))
    is_dim_room_query = bool(re.search(
        r'\b(?:thieu\s+(?:anh\s+)?sang|khong\s+du\s+(?:anh\s+)?sang|anh\s+sang\s+yeu|anh\s+sang\s+thap|phong\s+toi|can\s+bat\s+den)\b',
        q_norm,
    ))

    # Nhận diện mốc không gian lân cận ("gần ...", "sát ...", "cạnh ...", "quanh ...")
    has_building_proximity = bool(
        matched_building and re.search(
            r'\b(?:gan|sat(?:\s+canh)?|canh|xung\s+quanh|quanh)\s+(?:toa\s+nha\s+|khu\s+)?' + re.escape(_normalize(matched_building.name)) + r'(?!\w)',
            q_norm,
        )
    )
    near_landmark = _env.find_landmark(q_norm, active_campus.pk if active_campus else None)
    is_near_green_filter = bool(re.search(
        r'\b(?:gan|sat|canh|quanh)\s+(?:nhieu\s+)?(?:mang\s+xanh|cay\s+xanh|khong\s+gian\s+xanh|cong\s+vien|vuon)\b',
        q_norm,
    )) and near_landmark is None

    # Nhận diện loại hình tìm kiếm chuyên sâu
    is_free_room_query = any(k in q_norm for k in [
        'phong trong', 'phong ranh', 'phong tu hoc', 'trong tiet', 'khong co lich',
        'danh sach phong trong', 'phong hoc trong', 'phong con trong', 'day bu', 'tim phong',
        'phong trong thoang mat', 'phong thoang mat trong', 'phong mat trong',
        'muon phong', 'doi phong', 'phong on thi', 'phong on bai', 'phong hoc nhom',
        'phong day bu', 'tim phong trong', 'con phong nao trong', 'phong chua co lop'
    ]) or (
        any(w in q_norm for w in ['phong', 'lop', 'giang duong']) and
        any(w in q_norm for w in ['trong', 'ranh', 'day bu', 'tu hoc', 'chua co lich', 'muon phong', 'on thi'])
    )

    # Nhận diện bãi gửi xe râm mát / có bóng cây (không bắt khi người dùng gõ 'gần bãi đậu xe')
    has_parking_subject = bool(re.search(
        r'(?<!gan\s)(?<!sat\s)(?<!canh\s)(?<!quanh\s)\b(?:bai\s+xe|bai\s+gui\s+xe|bai\s+dau\s+xe|bai\s+do\s+xe|cho\s+gui\s+xe|cho\s+dau\s+xe|nha\s+xe)\b',
        q_norm,
    ))
    is_shaded_parking_query = (
        has_parking_subject
        and not any(k in q_norm for k in ['thieu cay', 'thieu bong', 'bo sung cay', 'can trong', 'khong co bong'])
        and (
            has_negated_heat
            or any(k in q_norm for k in ['mat', 'ram', 'bong mat', 'bong cay', 'bong ram', 'nhieu cay', 'che nang', 'che mat'])
        )
    )

    # Nhận diện không gian nghỉ trưa / học nhóm / đọc sách ngoài trời
    is_outdoor_rest_query = (
        not is_free_room_query and not has_parking_subject and any(k in q_norm for k in [
            'cho nghi trua', 'nghi trua mat', 'khu vuc nghi trua', 'ngoi nghi trua',
            'hoc nhom ngoai troi', 'doc sach ngoai troi', 'ngoi mat ngoai troi', 'sinh hoat ngoai troi',
            'cho ngoi mat', 'cho ngoi cho', 'ngoi cho chuyen tiet', 'khong gian thu gian',
            'bai co mat', 'bai co ram', 'tham co mat', 'tham co ram', 'vuon hoa mat', 'ngoi doc sach'
        ])
    )

    is_shade_query = (not is_shaded_parking_query and not is_outdoor_rest_query) and any(k in q_norm for k in [
        'bong mat', 'ram mat', 'vung ram', 'bong cay', 'duoi tan cay', 'che bong', 'bong ram',
        'khu vuc co bong mat', 'vung co bong mat', 'khu vuc bong mat', 'co bong mat'
    ])
    detected_radius = 7.0
    m_rad = re.search(r'(?:ban\s*kinh|duoi|cach)\s*(\d+(?:\.\d+)?)\s*m\b', q_norm) or re.search(r'ban\s*kinh\s*(\d+(?:\.\d+)?)\s*m?', q_norm)
    if m_rad:
        detected_radius = float(m_rad.group(1))

    is_ideal_study_query = any(k in q_norm for k in [
        'phong thoang mat du sang', 'thoang mat du sang', 'hoc tap ly tuong', 'phong hoc ly tuong',
        'phong mat du sang', 'tien nghi tot', 'phong ly tuong'
    ])

    is_hot_room_query = (not has_negated_heat and not is_shaded_parking_query) and (
        has_negated_cool
        or (temp_min is not None and any(w in q_norm for w in ['phong', 'lop', 'giang duong']))
        or any(k in q_norm for k in [
            'nhiet do cao', 'co nhiet do cao', 'nhiet do rat cao', 'nhiet do tren',
            'oi buc', 'phong oi', 'phong nong', 'phong bi nong', 'phong bi ham', 'ham nong',
            'khi hau nong', 'nong nuc', 'khi hau oi buc', 'phong bi nang', 'phong hap thu nhiet',
            'can bat dieu hoa', 'can dieu hoa', 'bi buc', 'kem thong thoang'
        ])
        or (
            any(w in q_norm for w in ['phong', 'lop', 'giang duong']) and
            any(w in q_norm for w in ['nhiet do cao', 'nong', 'oi buc', 'ham']) and
            not any(w in q_norm for w in ['mat', 'thoang'])
        )
    )

    is_cool_query = not is_hot_room_query and not is_shaded_parking_query and not is_outdoor_rest_query and (
        is_ideal_study_query
        or (has_negated_heat and any(w in q_norm for w in ['phong', 'lop', 'giang duong', 'van phong', 'lab', 'thuc hanh']))
        or (temp_max is not None and any(w in q_norm for w in ['phong', 'lop', 'giang duong']))
        or any(k in q_norm for k in [
            'thoang mat', 'phong mat', 'mat me', 'phong thoang',
            'khi hau mat', 'khi hau', 'nhiet do mat', 'de chiu', 'khi hau de chiu',
            'khi hau tot', 'vi khi hau tot', 'khi hau on dinh', 'thoi tiet tot',
            'khong khi mat', 'gio thoang', 'vi khi hau'
        ])
        or (('mat' in q_norm.split() or 'mat' in q_norm) and any(w in q_norm for w in ['phong', 'lop', 'khi hau', 'khong gian', 'vi tri', 'cho']))
    )

    # Nhận diện giao thoa Thời khóa biểu × Vi khí hậu: Lớp đang học / phòng có tiết học bị nóng (hoặc thoáng mát)
    has_specific_class_code = bool(re.search(r'\b\d{1,2}(?:_?dh_?|_?đh_?|_?cd_?)[a-z]{2,6}\d*\b', q_norm)) or bool(re.search(r'\b1[0-9][a-z]{2,6}\d*\b', q_norm))
    is_occupied_climate_query = (
        not is_free_room_query
        and not has_specific_class_code
        and (is_hot_room_query or is_cool_query or 'dieu hoa' in q_norm)
        and (
            any(k in q_norm for k in [
                'lop dang hoc', 'phong dang hoc', 'phong co tiet', 'phong co lich',
                'phong dang day', 'dang co lop', 'dang co tiet', 'lop hoc can bat dieu hoa',
                'phong hoc can bat dieu hoa', 'lop hoc o phong nong', 'lop hoc bi nong',
                'lop hoc chiu nong', 'ca hoc bi nong', 'tiet hoc bi nong'
            ])
            or (
                any(k in q_norm for k in ['dang hoc', 'co tiet', 'co lich hoc'])
                and any(k in q_norm for k in ['nong', 'oi buc', 'dieu hoa', 'thoang mat', 'mat'])
            )
        )
    )

    # Nhận diện truy vấn xếp hạng Tiếp cận Không gian xanh 2D/3D
    is_green_access_query = any(k in q_norm for k in [
        'tiep can khong gian xanh', 'tiep can xanh', 'tiep can mang xanh',
        'khoang cach den mang xanh', 'xa mang xanh', 'xa cay xanh', 'xa khong gian xanh',
        'gan mang xanh nhat', 'gan cay xanh nhat', 'thieu tiep can xanh', 'thieu tiep can khong gian xanh'
    ])

    is_bright_query = (not is_dim_room_query) and (is_ideal_study_query or any(k in q_norm for k in ['du anh sang', 'anh sang tu nhien', 'du sang', 'sang sua', 'anh sang tot']))
    is_thirsty_query = any(k in q_norm for k in ['can tuoi', 'kho han', 'stress nhiet', 'tuoi nuoc', 'thieu nuoc', 'kho nong', 'tuoi cay'])
    
    is_high_green_query = (not is_shaded_parking_query) and any(k in q_norm for k in [
        'mat do phu xanh cao', 'phu xanh cao', 'nhieu cay xanh', 'nhieu cay', 'cay bao phu',
        'do phu xanh cao', 'khu vuc phu xanh cao', 'phu xanh day', 'do che phu cao'
    ])
    is_low_green_query = (not is_green_access_query) and any(k in q_norm for k in [
        'mat do phu xanh thap', 'phu xanh thap', 'it cay xanh', 'it cay', 'thieu cay',
        'do phu xanh thap', 'khu vuc phu xanh thap', 'khong co cay', 'tro troi',
        'can trong cay', 'can trong them cay', 'do che phu thap'
    ])
    is_general_green_density_query = (
        not is_high_green_query and not is_low_green_query and not is_green_access_query and not is_near_green_filter
        and any(k in q_norm for k in [
            'mat do phu xanh', 'do phu xanh', 'ti le phu xanh', 'dien tich xanh', 'khong gian xanh', 'do che phu'
        ])
    )

    is_tree_care_query = any(k in q_norm for k in [
        'cay can cham soc', 'can cham soc', 'cay can cat tia', 'cat tia cay', 'cat tia',
        'sau benh', 'cay bi benh', 'cay sau benh', 'cay gay do', 'nguy co gay do',
        'cham soc cay', 'tiem an rui ro', 'mua mua bao', 'an toan cay xanh'
    ])

    is_heat_island_query = not is_hot_room_query and not is_shaded_parking_query and any(k in q_norm for k in [
        'vi tri nang nong', 'hap thu nhiet', 'hap thu nhiet cao', 'be tong hoa',
        'nang nong', 'khu vuc nang', 'cho nang', 'nang gat', 'dao nhiet do thi', 'bai xe nang'
    ])

    # ── PHÂN TÍCH KHU VỰC THIẾU CÂY XANH / CẦN BỔ SUNG BÓNG MÁT (ưu tiên cao nhất) ──
    is_deficit_query = any(k in q_norm for k in [
        'thieu cay', 'thieu bong mat', 'thieu bong ram', 'thieu phu xanh', 'thieu mang xanh',
        'bo sung cay', 'bo sung bong mat', 'can phu xanh', 'cap phu xanh', 'can trong them cay',
        'can trong cay', 'can them cay', 'can them bong mat', 'can trong bo sung',
        'khong co bong mat', 'chua co bong mat', 'khong co bong ram', 'trong them cay',
        'nang nong can trong', 'nang chieu can trong',
    ])
    if is_deficit_query:
        _def_hour = target_hour
        if _def_hour is None:
            _def_hour = {"sang": 9.5, "trua": 12.5, "chieu": 14.0, "toi": 13.0}.get(detected_session)
        zones, meta = _env.analyze_tree_deficit_zones(
            campus_id=active_campus.pk if active_campus else None,
            target_hour=_def_hour,
        )
        d_results = []
        d_polys = []
        for z in zones:
            d_results.append({
                "type": "deficit_zone", "label": "Cần bổ sung cây", "icon": "🌱",
                "id": z["id"], "name": z["name"],
                "campus": z["campus"], "campus_pk": z["campus_pk"],
                "kind": z["kind"], "kind_label": z["kind_label"],
                "priority": z["priority"], "color": z["color"],
                "total_sqm": z["total_sqm"], "unshaded_sqm": z["unshaded_sqm"],
                "deficit_pct": z["deficit_pct"], "trees_needed": z["trees_needed"],
                "trees_near": z["trees_near"], "surface_temp": z["surface_temp"],
                "description": z["description"], "advice": z["advice"],
                "env_note": f"{z['priority']} · Hở nắng {z['deficit_pct']}% · Đề xuất +{z['trees_needed']} cây · ~{z['surface_temp']}°C",
                "lat": z["lat"], "lng": z["lng"], "geojson": z["geojson"],
                "_score": 4000 - _env._PRIORITY_RANK[z["priority"]] * 300 + int(z["unshaded_sqm"] / 10),
            })
            if z["geojson"]:
                d_polys.append({
                    "id": z["id"], "name": z["name"], "tier": "Deficit",
                    "priority": z["priority"], "tree_count": z["trees_needed"],
                    "area_sqm": z["unshaded_sqm"], "deficit_pct": z["deficit_pct"],
                    "color": z["color"], "geojson": z["geojson"],
                    "lat": z["lat"], "lng": z["lng"],
                    "description": z["description"] + " " + z["advice"],
                })
        d_results.sort(key=lambda x: -x["_score"])
        for x in d_results:
            x.pop("_score", None)
        d_hints = []
        if active_campus:
            d_hints.append(f"Cơ sở: {active_campus.name}")
        d_hints.append(
            f"Khu vực cần bổ sung cây xanh (nắng {meta['hour_label']}{meta['note']} · "
            f"{meta['air_temp']}°C · ~{meta['surface_temp']}°C bề mặt)"
        )
        if zones:
            d_hints.append(f"Tổng hở nắng {meta['total_unshaded_sqm']} m² · đề xuất +{meta['total_trees_needed']} cây")
        d_resp = {"results": d_results, "hint": " · ".join(d_hints)}
        if d_polys:
            d_resp["highlight_polygons"] = d_polys
        return JsonResponse(d_resp)

    is_smart_spatial_query = (
        is_cool_query or is_hot_room_query or is_bright_query or is_dim_room_query or is_thirsty_query or
        is_high_green_query or is_low_green_query or is_general_green_density_query or
        is_free_room_query or is_shade_query or is_tree_care_query or is_heat_island_query or
        is_shaded_parking_query or is_outdoor_rest_query or is_occupied_climate_query or
        is_green_access_query or is_near_green_filter or bool(near_landmark)
    )

    # Chuẩn hóa chuỗi tìm kiếm text — loại bỏ các từ ngữ chức năng/thời gian để không bắt nhầm entity
    rem = q_norm
    if near_landmark and not is_shade_query:
        rem = re.sub(
            r'\b(?:gan|sat(?:\s+canh)?|canh|xung\s+quanh|quanh)\s+(?:khu\s+vuc\s+|vung\s+|cho\s+)?'
            r'(?:bai\s+dau\s+xe|bai\s+gui\s+xe|bai\s+do\s+xe|bai\s+xe|nha\s+xe|toa\s+nha|toa|phong|lop|khu|mang\s+xanh)?\s*'
            + re.escape(_normalize(near_landmark["name"])),
            ' ',
            rem,
        )
        rem = re.sub(r'\b(?:gan|sat(?:\s+canh)?|canh|xung\s+quanh|quanh)\s+(?:cang\s+tin|can\s+tin|ctsv|bai\s+dau\s+xe|bai\s+gui\s+xe|bai\s+xe)\b', ' ', rem)
    if is_near_green_filter:
        rem = re.sub(r'\b(?:gan|sat|canh|quanh)\s+(?:nhieu\s+)?(?:mang\s+xanh|cay\s+xanh|khong\s+gian\s+xanh|cong\s+vien|vuon)\b', ' ', rem)
    if matched_campus:
        rem = rem.replace(_normalize(matched_campus.name), " ")
    if matched_building:
        rem = rem.replace(_normalize(matched_building.name), " ")
    for stop in [
        "co so", "toa nha", "toa", "tang tret", "tang thap", "tang cao", "tang",
        "khu vuc", "o", "tai", "thuoc", "danh sach", "cho toi", "xem", "tim", "nhat"
    ]:
        rem = re.sub(r'(?<!\w)' + re.escape(stop) + r'(?!\w)', ' ', rem)
    if detected_level is not None:
        rem = re.sub(r'\b\d+\b', ' ', rem, count=1)
    if m_h:
        rem = rem.replace(m_h.group(0), ' ')
    if m_per:
        rem = rem.replace(m_per.group(0), ' ')
    if m_rad:
        rem = rem.replace(m_rad.group(0), ' ')
    if m_tmax:
        rem = rem.replace(m_tmax.group(0), ' ')
    if m_tmin:
        rem = rem.replace(m_tmin.group(0), ' ')
    if m_top:
        rem = rem.replace(m_top.group(0), ' ')
    for sw in [
        'khong nong', 'khong bi nong', 'khong oi buc', 'do nong', 'it nang', 'khong nang', 'tranh nang', 'ne nang',
        'khong mat', 'kem thong thoang', 'kem thoang', 'thieu anh sang', 'thieu sang', 'khong du sang', 'can bat den',
        'khi hau mat', 'thoang mat', 'mat me', 'khi hau', 'de chiu', 'khi hau de chiu',
        'nhiet do cao', 'co nhiet do cao', 'nhiet do rat cao', 'nhiet do mat', 'nhiet do',
        'oi buc', 'ham nong', 'nong nuc', 'nong', 'can bat dieu hoa', 'can dieu hoa',
        'phong trong', 'phong ranh', 'muon phong', 'doi phong', 'on thi', 'on bai',
        'bong mat', 'ram mat', 'ban kinh',
        'mat do phu xanh cao', 'mat do phu xanh thap', 'mat do phu xanh',
        'phu xanh cao', 'phu xanh thap', 'do phu xanh cao', 'do phu xanh thap', 'do phu xanh',
        'can cham soc', 'cat tia', 'nang nong', 'hap thu nhiet',
        'khu vuc co bong mat', 'vung co bong mat', 'co bong mat',
        'cho nghi trua', 'nghi trua', 'ngoai troi', 'tiep can khong gian xanh', 'tiep can xanh'
    ]:
        rem = re.sub(r'(?<!\w)' + re.escape(sw) + r'(?!\w)', ' ', rem)
    for sw in [
        'buoi sang', 'buoi trua', 'buoi chieu', 'buoi toi', 'giua trua', 'sang', 'trua', 'chieu', 'toi',
        'thu 2', 'thu 3', 'thu 4', 'thu 5', 'thu 6', 'thu 7',
        'thu hai', 'thu ba', 'thu tu', 'thu bon', 'thu nam', 'thu sau', 'thu bay',
        't2', 't3', 't4', 't5', 't6', 't7', 'cn',
        'chu nhat', 'hom nay', 'chieu nay', 'sang nay', 'trua nay', 'toi nay', 'ngay mai', 'mai',
        'lich giang day', 'lich day', 'gio day', 'tiet day', 'ca day', 'tkb day',
        'thoi khoa bieu', 'tkb', 'lich hoc', 'gio hoc', 'tiet hoc', 'ca hoc', 'mon hoc',
        'thay giao', 'co giao', 'giang vien', 'thac si', 'tien si', 'pho giao su', 'giao su',
        'thay', 'gv', 'ths', 'ts', 'pgs', 'gs'
    ]:
        rem = re.sub(r'(?<!\w)' + re.escape(sw) + r'(?!\w)', ' ', rem)

    # Đồng nghĩa tiện ích phổ biến trong khuôn viên trường
    rem = re.sub(r'\bcang\s+tin\b', 'can tin', rem)
    rem = re.sub(r'\bctsv\b', 'cong tac sinh vien', rem)
    rem = re.sub(r'\b(?:tai\s+vu|dong\s+hoc\s+phi|hoc\s+phi)\b', 'ke toan', rem)
    rem = re.sub(r'\bchuan\s+dau\s+ra\b', 'dau ra', rem)

    clean_term = re.sub(r'\s+', ' ', rem).strip()

    # Core term loại bỏ các tiền tố loại hình đối tượng
    core_term = clean_term
    for prefix in ["bai xe", "bai gui xe", "bai dau xe", "bai do xe", "nha xe", "phong", "cay xanh", "mang xanh"]:
        core_term = re.sub(r'(?<!\w)' + re.escape(prefix) + r'(?!\w)', ' ', core_term)
    if matched_room_kw:
        core_term = re.sub(r'(?<!\w)' + re.escape(matched_room_kw) + r'(?!\w)', ' ', core_term)
    if matched_green_kw:
        core_term = re.sub(r'(?<!\w)' + re.escape(matched_green_kw) + r'(?!\w)', ' ', core_term)
    core_term = re.sub(r'\s+', ' ', core_term).strip()

    q_lower = q.casefold()
    has_explicit_teach_kw = (
        bool(re.search(r'\b(?:lich\s+day|lich\s+giang\s+day|gio\s+day|tiet\s+day|ca\s+day|tkb\s+day)\b', q_norm))
        or bool(re.search(r'\b(?:thay|thay\s+giao|co\s+giao|giang\s+vien|gv)\b', q_norm))
        or bool(re.search(r'\b(?:ths|ts|pgs|gs)\b', q_norm))
    )
    _NON_LECTURER_CO_NEXT = {
        'so', 'bong', 'cay', 'mat', 'nhiet', 'gio', 'anh', 'khi', 'tiet', 'lich', 'lop',
        'phong', 'khu', 'cho', 'mai', 'dieu', 'quat', 'du', 'do', 'muc', 'nguy', 'tiem',
        'ram', 'nang', 'the', 'trong', 'xanh', 'gai', 'hoa', 'nghi', 'nhieu', 'it'
    }
    m_co_name = re.search(r'\bco\s+([a-z]+)', q_norm)
    is_co_female_lecturer = False
    if m_co_name and m_co_name.group(1) not in _NON_LECTURER_CO_NEXT:
        if 'cô ' in q_lower:
            is_co_female_lecturer = True
        elif not any(acc in q_lower for acc in ('có ', 'cỏ ', 'cố ', 'cổ ', 'cọ ')) and not is_smart_spatial_query and not detected_room_type:
            is_co_female_lecturer = True

    is_lecturer_query = (not is_occupied_climate_query) and (has_explicit_teach_kw or is_co_female_lecturer)

    is_class_schedule_query = (not is_occupied_climate_query and not is_free_room_query) and (
        any(k in q_norm for k in ['lich hoc', 'tkb', 'thoi khoa bieu', 'tiet hoc', 'gio hoc', 'mon hoc'])
        or bool(re.search(r'\blop\s+[a-z0-9_]+', q_norm))
        or bool(re.search(r'\bk\d{2}\b', q_norm))
        or bool(re.search(r'\bk?\d{1,2}(?:_?dh_?|_?đh_?|_?cd_?)?[a-z]{2,6}\d*(?:_?[a-z])?\b', q_norm))
    )

    is_schedule_query = is_class_schedule_query or is_lecturer_query

    if is_schedule_query:
        detected_room_type = None
        matched_room_kw = None
        is_room_intent = False
    else:
        is_room_intent = bool(detected_room_type) or any(w in q_norm for w in ['phong', 'giang duong', 'lab', 'thuc hanh', 've sinh'])

    is_tree_query = (('cay' in clean_term.split()) or ('cay xanh' in q_norm) or ('tan cay' in q_norm) or is_tree_care_query) and not is_shade_query and not is_schedule_query and not is_shaded_parking_query and not is_green_access_query
    is_parking_query = (('bai xe' in q_norm) or ('nha xe' in q_norm) or ('xe' in clean_term.split()) or ('gui xe' in q_norm) or ('do xe' in q_norm) or is_heat_island_query or is_shaded_parking_query) and not is_schedule_query and not is_shade_query
    is_green_query = (
        ('mang xanh' in q_norm)
        or (detected_green_type is not None)
        or ('co' in clean_term.split() and not is_room_intent and not is_cool_query and not is_free_room_query and not is_shade_query and not is_schedule_query)
        or ('vuon' in clean_term.split())
    ) and not is_schedule_query and not is_green_access_query and not is_near_green_filter

    if detected_room_type or detected_green_type or is_tree_query or is_parking_query:
        target_phrase = core_term
    else:
        target_phrase = core_term or clean_term

    target_words = set(target_phrase.split()) if target_phrase else set()

    has_specific_filter = bool(
        target_phrase or detected_room_type or detected_level or detected_level_mode
        or detected_green_type or is_tree_query or is_parking_query or is_smart_spatial_query
    )

    results = []
    highlight_polygons = []
    free_rooms_group = None
    empty_climate_hint = ""

    # Bộ nhớ đệm không gian phòng (1 câu truy vấn PostGIS duy nhất khi cần tính toán vi khí hậu phòng)
    _rooms_spatial_cache = None
    def _get_rooms_spatial():
        nonlocal _rooms_spatial_cache
        if _rooms_spatial_cache is None:
            _rooms_spatial_cache = _env.get_all_rooms_spatial(campus_id=active_campus.pk if active_campus else None)
        return _rooms_spatial_cache

    # ════════════════════════════════════════════════════
    # 0. TÌM KIẾM PHÒNG TRỐNG (FREE ROOM FINDER)
    # ════════════════════════════════════════════════════
    target_room_type = None
    if is_free_room_query:
        target_campus_pk = active_campus.pk if active_campus else None
        target_room_type = detected_room_type
        if any(k in q_norm for k in ['phong hoc', 'lop hoc', 'giang duong', 'phong hoc thoang mat', 'phong hoc trong', 'day bu', 'on thi']):
            target_room_type = 'classroom'
        elif any(k in q_norm for k in ['thuc hanh', 'lab', 'phong thuc hanh', 'phong may']):
            target_room_type = 'lab'
        elif any(k in q_norm for k in ['van phong', 'phong lam viec']):
            target_room_type = 'office'

        free_bld_filter = matched_building.pk if (matched_building and not has_building_proximity) else None
        free_rooms_group = _sched.find_free_rooms(
            campus_id=target_campus_pk,
            day=detected_day,
            session=detected_session,
            start_period=detected_start_period,
            end_period=detected_end_period,
            building_id=free_bld_filter,
            room_type=target_room_type,
        )
        free_room_label = "Phòng học trống" if target_room_type == 'classroom' else ("Phòng thực hành trống" if target_room_type == 'lab' else "Phòng trống")
        free_rooms_group["room_label"] = free_room_label.lower()

        raw_free_list = free_rooms_group.get("free_rooms", [])
        if detected_level is not None:
            raw_free_list = [r for r in raw_free_list if r.get("level") == detected_level]
        elif detected_level_mode == "low":
            raw_free_list = [r for r in raw_free_list if (r.get("level") or 1) <= 2]
        elif detected_level_mode == "high":
            raw_free_list = [r for r in raw_free_list if (r.get("level") or 1) >= 4]

        room_ids = [r["room_id"] for r in raw_free_list]
        rooms_dict = {r.pk: r for r in Room.objects.filter(pk__in=room_ids).select_related("floor__building__campus")}
        lm_room_dists = (
            _env.compute_entity_distances("room", near_landmark["geom_wkt"], campus_id=target_campus_pk)
            if near_landmark else {}
        )

        # Xác định khung giờ đánh giá vi khí hậu
        hour_eval = _resolve_climate_hour(default_daytime=10.0, prefer_peak_heat=is_hot_room_query)

        is_climate_filtering = bool(
            is_cool_query or is_ideal_study_query or is_bright_query or is_dim_room_query
            or is_hot_room_query or is_near_green_filter
        )
        spatial_map = _get_rooms_spatial() if is_climate_filtering else {}
        collected_evals = []

        for r_info in raw_free_list:
            base_score = 3500
            env_note = f"✅ Trống {free_rooms_group['session_label']} ({free_rooms_group['day_label']})"
            is_matched_climate = True

            room_obj = rooms_dict.get(r_info["room_id"])
            if room_obj and is_climate_filtering:
                pred = _env.predict_room_environment(room_obj, target_hour=hour_eval, spatial=spatial_map.get(room_obj.pk))
                eval_info = pred.get("evaluation") or {}
                spatial_info = pred.get("spatial") or {}
                t = pred.get("temperature", 30.0)
                lux = pred.get("light_intensity", 500)
                sc = eval_info.get("score") or 0
                badge = eval_info.get("badge", "Mát mẻ")
                status_level = eval_info.get("status_level", "normal")

                if is_near_green_filter and not (spatial_info.get("near_green") or spatial_info.get("tree_count", 0) >= 3):
                    is_matched_climate = False

                if temp_max is not None and t > temp_max:
                    is_matched_climate = False
                if temp_min is not None and t < temp_min:
                    is_matched_climate = False

                if is_hot_room_query:
                    if temp_min is None and t < 33.0 and status_level != "warning":
                        is_matched_climate = False
                    comfort_bonus = int((t - 25.0) * 80)
                    base_score += comfort_bonus
                    env_note = (
                        f"✅ Trống {free_rooms_group['session_label']} · "
                        f"🔥 Oi bức ({t}°C lúc {pred['time_label']} · {spatial_info.get('tier_label', '')})"
                    )
                elif is_dim_room_query:
                    if lux >= 260:
                        is_matched_climate = False
                    base_score += max(0, 400 - int(lux))
                    env_note = (
                        f"✅ Trống {free_rooms_group['session_label']} · "
                        f"💡 Thiếu sáng ({int(lux)} Lux lúc {pred['time_label']} · Cần bật đèn)"
                    )
                elif is_bright_query and not (is_cool_query or is_ideal_study_query):
                    if lux < 350:
                        is_matched_climate = False
                    base_score += int(lux)
                    env_note = (
                        f"✅ Trống {free_rooms_group['session_label']} · "
                        f"☀️ Đủ sáng ({int(lux)} Lux lúc {pred['time_label']} · {t}°C)"
                    )
                else:
                    if temp_max is None and status_level == "warning" and t > 33.5:
                        is_matched_climate = False
                    comfort_bonus = int((35.0 - t) * 60) + sc
                    base_score += comfort_bonus
                    env_note = (
                        f"✅ Trống {free_rooms_group['session_label']} · "
                        f"{badge} ({t}°C lúc {pred['time_label']} · {int(lux)} Lux · {spatial_info.get('tier_label', '')})"
                    )

            if near_landmark and r_info["room_id"] in lm_room_dists:
                d_m = lm_room_dists[r_info["room_id"]]
                base_score += max(0, 400 - int(d_m * 6))
                dist_tag = f"📍 Sát {near_landmark['name']}" if d_m <= 2.0 else f"📍 Cách {near_landmark['name']} {d_m:.0f}m"
                env_note = f"{dist_tag} · {env_note}"

            collected_evals.append((r_info, base_score, env_note, is_matched_climate))

        # Nếu có điều kiện vi khí hậu, lọc danh sách phòng
        if is_climate_filtering:
            matching_items = [item for item in collected_evals if item[3]]
            if not matching_items and collected_evals and temp_min is None and temp_max is None:
                collected_evals.sort(key=lambda x: -x[1])
                matching_items = collected_evals[:5]
            filtered_free_rooms = matching_items
        else:
            filtered_free_rooms = collected_evals

        needs_group_sync = bool(
            is_climate_filtering or detected_level is not None or detected_level_mode is not None or near_landmark
        )
        if needs_group_sync:
            rebuilt_rooms = [item[0] for item in filtered_free_rooms]
            filtered_buildings_dict = {}
            for r_item in rebuilt_rooms:
                b_id = r_item.get("building_id")
                fl_id = r_item.get("floor_id")
                if not b_id or not fl_id:
                    continue
                b_entry = filtered_buildings_dict.setdefault(b_id, {
                    "building_id": b_id,
                    "building_name": r_item.get("building_name", ""),
                    "campus_pk": r_item.get("campus_pk"),
                    "campus_name": r_item.get("campus_name", ""),
                    "floors": {}
                })
                f_entry = b_entry["floors"].setdefault(fl_id, {
                    "floor_id": fl_id,
                    "floor_name": r_item.get("floor_name", ""),
                    "level": r_item.get("level", 1),
                    "rooms": []
                })
                f_entry["rooms"].append(r_item)

            new_buildings_tree = []
            for b_id, b_info in filtered_buildings_dict.items():
                fl_list = list(b_info["floors"].values())
                fl_list.sort(key=lambda x: x["level"])
                new_buildings_tree.append({
                    "building_id": b_info["building_id"],
                    "building_name": b_info["building_name"],
                    "campus_pk": b_info["campus_pk"],
                    "campus_name": b_info["campus_name"],
                    "floors": fl_list,
                    "total_free": sum(len(f["rooms"]) for f in fl_list),
                })

            free_rooms_group["buildings"] = new_buildings_tree
            free_rooms_group["total_free"] = len(rebuilt_rooms)
            free_rooms_group["free_rooms"] = rebuilt_rooms

            if is_climate_filtering:
                if is_hot_room_query:
                    prefix = "phòng học nhiệt độ cao trống" if target_room_type == 'classroom' else ("phòng thực hành nhiệt độ cao trống" if target_room_type == 'lab' else "phòng nhiệt độ cao trống")
                elif is_bright_query and not (is_cool_query or is_ideal_study_query):
                    prefix = "phòng học đủ sáng trống" if target_room_type == 'classroom' else "phòng đủ sáng trống"
                else:
                    prefix = "phòng học thoáng mát trống" if target_room_type == 'classroom' else ("phòng thực hành thoáng mát trống" if target_room_type == 'lab' else "phòng thoáng mát trống")
                free_rooms_group["room_label"] = prefix

        for r_info, base_score, env_note, _ in filtered_free_rooms:
            results.append({
                "type": "free_room", "label": free_room_label, "icon": "🚪",
                "id": r_info["room_id"], "name": r_info["name"],
                "campus": r_info["campus_name"], "campus_pk": r_info["campus_pk"],
                "building_id": r_info["building_id"],
                "building_name": r_info["building_name"],
                "floor_id": r_info["floor_id"],
                "floor_name": r_info["floor_name"],
                "level": r_info["level"],
                "room_type": r_info["room_type"],
                "room_type_label": r_info["room_type_label"],
                "env_note": env_note,
                "lat": r_info["lat"], "lng": r_info["lng"],
                "_score": base_score,
            })

    # ════════════════════════════════════════════════════
    # 0.1 TÌM KIẾM CỤM TÁN CÂY BÓNG MÁT (SHADE CANOPY CLUSTERS)
    # ════════════════════════════════════════════════════
    near_name = near_landmark["name"] if near_landmark else ""
    if is_shade_query:
        target_campus_pk = active_campus.pk if active_campus else None
        near_wkt = near_landmark["geom_wkt"] if near_landmark else None

        clusters = _env.find_shade_canopy_clusters(
            campus_id=target_campus_pk,
            radius_m=min(detected_radius, 7.0),
            near_wkt=near_wkt,
            near_name=near_name,
            user_proximity_dist=detected_radius if m_rad else None,
        )
        for c in clusters:
            results.append({
                "type": "shade_zone", "label": "Bóng mát", "icon": "🌳",
                "id": c["id"], "name": c["name"],
                "species": c["species_list"],
                "campus": c["campus"], "campus_pk": c["campus_pk"],
                "tree_count": c["tree_count"],
                "area_sqm": c["area_sqm"],
                "search_radius_m": c["search_radius_m"],
                "canopy_radius_m": c["canopy_radius_m"],
                "description": c["description"],
                "env_note": c["badge"],
                "lat": c["lat"], "lng": c["lng"],
                "geojson": c["geojson"],
                "_score": 3800 + c["tree_count"] * 20,
            })
            if c.get("geojson"):
                highlight_polygons.append({
                    "id": c["id"],
                    "name": c["name"],
                    "tier": "Shade",
                    "tree_count": c["tree_count"],
                    "area_sqm": c["area_sqm"],
                    "color": "#16a34a",
                    "geojson": c["geojson"],
                    "lat": c["lat"],
                    "lng": c["lng"],
                    "description": c["description"],
                })

    # ════════════════════════════════════════════════════
    # 0.2 TÌM KIẾM CÂY CẦN CHĂM SÓC & AN TOÀN MÙA MƯA BÃO (TREE CARE)
    # ════════════════════════════════════════════════════
    if is_tree_care_query:
        target_campus_pk = active_campus.pk if active_campus else None
        near_wkt = near_landmark["geom_wkt"] if near_landmark else None
        safety_trees = _env.analyze_tree_safety_risks(
            campus_id=target_campus_pk,
            near_wkt=near_wkt,
            near_name=near_name,
        )
        for t_info in safety_trees:
            results.append({
                "type": "tree", "label": "Cây cần chăm sóc", "icon": "⚠️",
                "id": t_info["id"], "name": t_info["species"],
                "campus": t_info["campus"],
                "campus_pk": t_info["campus_pk"],
                "health": HEALTH.get(t_info["health_status"], t_info["health_status"]),
                "description": t_info["description"],
                "env_note": t_info["env_note"],
                "lat": t_info["lat"], "lng": t_info["lng"],
                "_score": 3900 + t_info["risk_bonus"],
                "images": t_info["images"],
            })

    # ════════════════════════════════════════════════════
    # 0.3 TÌM KIẾM BÃI XE RÂM MÁT HOẶC VỊ TRÍ NẮNG NÓNG (SHADED PARKING / HEAT ISLAND)
    # ════════════════════════════════════════════════════
    if is_shaded_parking_query:
        park_hour = _resolve_climate_hour(default_daytime=12.5, prefer_peak_heat=True)
        shaded_parks, _psun = _env.analyze_parking_shade(
            campus_id=active_campus.pk if active_campus else None,
            target_hour=park_hour,
        )
        for p in shaded_parks:
            results.append({
                "type": "parking", "label": "Bãi xe râm mát", "icon": "🅿️",
                "id": p["id"], "name": p["name"],
                "campus": p["campus"], "campus_pk": p["campus_pk"],
                "capacity": p["capacity"],
                "description": p["description"],
                "env_note": p["env_note"],
                "lat": p["lat"], "lng": p["lng"],
                "_score": 3850 + p["shaded_pct"] * 5 + p["trees_near"] * 10,
                "images": p["images"],
            })
            if p.get("geojson"):
                highlight_polygons.append({
                    "id": f"park_shade_{p['id']}",
                    "name": p["name"],
                    "tier": p["tier"],
                    "tree_count": p["trees_near"],
                    "area_sqm": p["total_sqm"],
                    "color": p["color"],
                    "geojson": p["geojson"],
                    "lat": p["lat"], "lng": p["lng"],
                    "description": p["description"],
                })
    elif is_heat_island_query:
        park_hour = _resolve_climate_hour(default_daytime=13.0, prefer_peak_heat=True)
        shaded_parks, _psun = _env.analyze_parking_shade(
            campus_id=active_campus.pk if active_campus else None,
            target_hour=park_hour,
        )
        shaded_parks.sort(key=lambda x: (x["shaded_pct"], -(x["total_sqm"] or 0)))
        for p in shaded_parks:
            unshaded_pct = 100 - p["shaded_pct"]
            results.append({
                "type": "parking", "label": "Khu vực nắng nóng", "icon": "☀️",
                "id": p["id"], "name": p["name"],
                "campus": p["campus"], "campus_pk": p["campus_pk"],
                "capacity": p["capacity"],
                "description": (
                    f"Bề mặt bê tông/nhựa hở nắng {unshaded_pct}%, nhiệt độ bề mặt ước tính ~{p['effective_temp']}°C lúc {p['hour_label']}. "
                    "Đề xuất trồng bổ sung cây bóng mát hoặc lắp mái che."
                ),
                "env_note": f"☀️ NẮNG NÓNG: Hở nắng {unshaded_pct}% · Bề mặt ~{p['effective_temp']}°C lúc {p['hour_label']}",
                "lat": p["lat"], "lng": p["lng"],
                "_score": 3800 + unshaded_pct * 3,
                "images": p["images"],
            })

    # ════════════════════════════════════════════════════
    # 0.4 GIAO THOA THỜI KHÓA BIỂU × VI KHÍ HẬU (LỚP ĐANG HỌC Ở PHÒNG NÓNG / MÁT)
    # ════════════════════════════════════════════════════
    occupied_climate_meta = None
    if is_occupied_climate_query:
        occ_data = _sched.find_occupied_classes_with_rooms(
            campus_id=active_campus.pk if active_campus else None,
            day=detected_day,
            session=detected_session,
            start_period=detected_start_period,
            end_period=detected_end_period,
            target_hour=target_hour,
            building_id=matched_building.pk if matched_building else None,
            room_type=detected_room_type,
        )
        occupied_climate_meta = occ_data
        spatial_map = _get_rooms_spatial()
        want_cool_occ = bool(is_cool_query and not is_hot_room_query and 'dieu hoa' not in q_norm)
        occ_candidates = []
        seen_occ_rooms = set()

        for item in occ_data.get("items", []):
            r_obj = item["room"]
            r_info = item["room_info"]
            ed = item["entry_dict"]
            if (r_obj.pk, ed["id"]) in seen_occ_rooms:
                continue
            seen_occ_rooms.add((r_obj.pk, ed["id"]))

            pred = _env.predict_room_environment(r_obj, target_hour=item["eval_hour"], spatial=spatial_map.get(r_obj.pk))
            t = pred["temperature"]
            eval_info = pred.get("evaluation") or {}
            sc = eval_info.get("score") or 0
            status_level = eval_info.get("status_level", "normal")

            if want_cool_occ:
                matched_occ = not (status_level == "warning" and t > 32.5)
                occ_score = 3900 + int((35.0 - t) * 70) + sc
                occ_icon = "🍃"
                occ_label = "Lớp đang học (Phòng mát)"
                clim_str = f"{eval_info.get('badge', 'Thoáng mát')} ({t}°C lúc {pred['time_label']})"
            else:
                matched_occ = (t >= 30.0 or status_level == "warning")
                occ_score = 3900 + int((t - 24.0) * 90)
                occ_icon = "🔥"
                occ_label = "Lớp học chịu nhiệt cao"
                clim_str = f"🔥 {t}°C lúc {pred['time_label']} · Cần bật điều hòa/quạt"

            cls_title = f"{ed['class_code']} ({ed['course_name']})" if ed.get("class_code") else ed["course_name"]
            env_note = f"📖 {cls_title} · {ed['day_label']} {ed['periods']} · {clim_str}"

            occ_candidates.append((matched_occ, occ_score, {
                "type": "room", "label": occ_label, "icon": occ_icon,
                "id": r_obj.pk, "name": f"{r_obj.name} — {ed['class_code'] or ed['course_name']}",
                "campus": r_info.get("campus_name", ""), "campus_pk": r_info.get("campus_pk"),
                "building_id": r_info.get("building_id"),
                "building_name": r_info.get("building_name", ""),
                "floor_id": r_info.get("floor_id"),
                "floor_name": r_info.get("floor_name", ""),
                "room_type": r_obj.room_type,
                "room_type_label": ROOM_TYPE_LABELS.get(r_obj.room_type, r_obj.room_type),
                "env_note": env_note,
                "lat": r_obj.geom.y, "lng": r_obj.geom.x, "_score": occ_score,
                "images": [
                    r_obj.image_1.name if r_obj.image_1 else None,
                    r_obj.image_2.name if r_obj.image_2 else None,
                    r_obj.image_3.name if r_obj.image_3 else None,
                ],
            }))

        matched_occ_list = [x[2] for x in occ_candidates if x[0]]
        if not matched_occ_list and occ_candidates:
            occ_candidates.sort(key=lambda x: -x[1])
            matched_occ_list = [x[2] for x in occ_candidates[:5]]
        results.extend(matched_occ_list)

    # ════════════════════════════════════════════════════
    # 0.5 KHÔNG GIAN NGHỈ TRƯA / HỌC NHÓM NGOÀI TRỜI (OUTDOOR REST & STUDY)
    # ════════════════════════════════════════════════════
    if is_outdoor_rest_query:
        rest_hour = _resolve_climate_hour(default_daytime=12.5)
        target_campus_pk = active_campus.pk if active_campus else None
        near_wkt = near_landmark["geom_wkt"] if near_landmark else None
        green_dists = _env.compute_entity_distances("green", near_wkt, campus_id=target_campus_pk) if near_wkt else {}

        green_analysis = _env.analyze_green_canopy_density(campus_id=target_campus_pk)
        green_objs = {g.pk: g for g in GreenArea.objects.filter(pk__in=[x["id"] for x in green_analysis])}

        for g in green_analysis:
            g_obj = green_objs.get(g["id"])
            pred_g = _env.predict_green_environment(g_obj, target_hour=rest_hour, spatial={"tree_count": g["tree_count"], "tier": g["tier"]}) if g_obj else None
            t_g = pred_g["temperature"] if pred_g else 29.0
            h_lbl = pred_g["time_label"] if pred_g else "12:30"
            if g["tier"] == "Thấp" and len(green_analysis) > 2:
                continue
            sc = 3850 + g["tree_count"] * 25 + int((35.0 - t_g) * 40)
            dist_prefix = ""
            if near_wkt and g["id"] in green_dists:
                dm = green_dists[g["id"]]
                sc += max(0, 350 - int(dm * 5))
                dist_prefix = f"📍 Cách {near_name} {dm:.0f}m · "

            env_note = f"{dist_prefix}{g['badge']} · ~{t_g}°C lúc {h_lbl} · {g['tree_count']} cây bóng mát ({g['area_sqm']} m²)"
            results.append({
                "type": "green", "label": "Không gian xanh mát", "icon": "🌿",
                "id": g["id"], "name": g["name"],
                "campus": g["campus"], "campus_pk": g["campus_pk"],
                "lat": g["lat"], "lng": g["lng"],
                "detail_type": GREEN_LABELS.get(g["type"], g["type"]),
                "description": g["advice"],
                "env_note": env_note,
                "geojson": g["geojson"],
                "_score": sc,
            })
            if g.get("geojson"):
                highlight_polygons.append({
                    "id": g["id"], "name": g["name"], "tier": g["tier"],
                    "tree_count": g["tree_count"], "area_sqm": g["area_sqm"],
                    "color": g["color"], "geojson": g["geojson"],
                    "lat": g["lat"], "lng": g["lng"],
                    "description": f"{env_note}. {g['advice']}",
                })

        clusters = _env.find_shade_canopy_clusters(
            campus_id=target_campus_pk, radius_m=6.5, near_wkt=near_wkt, near_name=near_name
        )
        for c in clusters:
            if c["tree_count"] < 2 and len(clusters) > 2:
                continue
            results.append({
                "type": "shade_zone", "label": "Bóng mát nghỉ ngơi", "icon": "🌳",
                "id": c["id"], "name": c["name"],
                "species": c["species_list"],
                "campus": c["campus"], "campus_pk": c["campus_pk"],
                "tree_count": c["tree_count"], "area_sqm": c["area_sqm"],
                "search_radius_m": c["search_radius_m"], "canopy_radius_m": c["canopy_radius_m"],
                "description": c["description"], "env_note": c["badge"],
                "lat": c["lat"], "lng": c["lng"], "geojson": c["geojson"],
                "_score": 3820 + c["tree_count"] * 25 - int(c.get("dist_m", 0) * 4),
            })

    # ════════════════════════════════════════════════════
    # 0.6 XẾP HẠNG TIẾP CẬN KHÔNG GIAN XANH 2D/3D (GREEN ACCESSIBILITY)
    # ════════════════════════════════════════════════════
    if is_green_access_query:
        acc_target = "room" if any(w in q_norm for w in ['phong', 'lop', 'giang duong']) else "building"
        prefer_far = not ('gan' in q_norm and 'xa' not in q_norm and 'thieu' not in q_norm)
        ranked_acc = _env.analyze_green_accessibility_ranking(
            campus_id=active_campus.pk if active_campus else None,
            target=acc_target,
            prefer_far=prefer_far,
        )
        for idx, item in enumerate(ranked_acc[:15]):
            rank_score = 3900 - idx * 25
            if acc_target == "room":
                tag_icon = "⚠️" if prefer_far else "🌿"
                env_note = (
                    f"{tag_icon} Khoảng cách 3D tới {item['green_name']}: {item['dist_3d_m']}m "
                    f"(ngang {item['horiz_m']}m · Tầng {item['level']}) · Cách cây xanh {item['tree_dist_m']}m"
                )
                results.append({
                    "type": "room",
                    "label": "Thiếu tiếp cận xanh" if prefer_far else "Tiếp cận xanh tốt",
                    "icon": "📏",
                    "id": item["id"], "name": item["name"],
                    "campus": item["campus"], "campus_pk": item["campus_pk"],
                    "building_id": item["building_id"], "building_name": item["building_name"],
                    "floor_id": item["floor_id"], "floor_name": item["floor_name"],
                    "room_type": item["room_type"],
                    "room_type_label": ROOM_TYPE_LABELS.get(item["room_type"], item["room_type"]),
                    "env_note": env_note,
                    "lat": item["lat"], "lng": item["lng"], "_score": rank_score,
                    "images": item["images"],
                })
            else:
                tag_icon = "⚠️ Xa mảng xanh" if prefer_far else "🌿 Gần mảng xanh"
                results.append({
                    "type": "building", "label": "Tiếp cận xanh", "icon": "🏢",
                    "id": item["id"], "name": item["name"],
                    "campus": item["campus"], "campus_pk": item["campus_pk"],
                    "env_note": f"{tag_icon}: Cách {item['green_name']} {item['horiz_m']}m · Cách cây xanh gần nhất {item['tree_dist_m']}m",
                    "lat": item["lat"], "lng": item["lng"], "_score": rank_score,
                    "images": item["images"],
                })

    # ════════════════════════════════════════════════════
    # 1. TÌM PHÒNG (ROOM)
    # ════════════════════════════════════════════════════
    is_explicit_outdoor_entity = bool((is_parking_query or is_tree_query or is_green_query) and not is_room_intent)
    if (not is_free_room_query and not is_schedule_query and not is_occupied_climate_query and
        not is_high_green_query and not is_low_green_query and not is_general_green_density_query and
        not is_shade_query and not is_tree_care_query and not is_heat_island_query and
        not is_shaded_parking_query and not is_outdoor_rest_query and not is_green_access_query and
        not is_explicit_outdoor_entity):
        room_qs = Room.objects.select_related("floor__building__campus")
        if active_campus:
            room_qs = room_qs.filter(floor__building__campus=active_campus)
        if matched_building and not has_building_proximity:
            room_qs = room_qs.filter(floor__building=matched_building)
        if detected_level is not None:
            room_qs = room_qs.filter(floor__level=detected_level)
        elif detected_level_mode == "low":
            room_qs = room_qs.filter(floor__level__lte=2)
        elif detected_level_mode == "high":
            room_qs = room_qs.filter(floor__level__gte=4)

        if detected_room_type:
            if detected_room_type == 'classroom':
                room_qs = room_qs.filter(room_type__in=['classroom', 'lab'])
            else:
                room_qs = room_qs.filter(room_type=detected_room_type)
        elif (is_hot_room_query or is_cool_query or is_dim_room_query) and any(k in q_norm for k in ['phong hoc', 'lop hoc', 'giang duong']):
            room_qs = room_qs.filter(room_type__in=['classroom', 'lab'])

        # Xác định nhãn phân loại (Phòng học / Phòng thực hành / Văn phòng / Nhà vệ sinh / Phòng)
        if detected_room_type == 'classroom' or any(k in q_norm for k in ['phong hoc', 'lop hoc', 'giang duong']):
            item_label = "Phòng học"
        elif detected_room_type == 'lab' or any(k in q_norm for k in ['thuc hanh', 'lab', 'phong may']):
            item_label = "Phòng thực hành"
        elif detected_room_type == 'office' or any(k in q_norm for k in ['van phong', 'phong lam viec']):
            item_label = "Văn phòng"
        elif detected_room_type == 'wc':
            item_label = "Nhà vệ sinh"
        else:
            item_label = "Phòng"

        need_room_spatial = bool(
            is_hot_room_query or is_cool_query or is_ideal_study_query
            or is_bright_query or is_dim_room_query or is_near_green_filter
        )
        spatial_map = _get_rooms_spatial() if need_room_spatial else {}
        lm_room_dists = (
            _env.compute_entity_distances("room", near_landmark["geom_wkt"], campus_id=active_campus.pk if active_campus else None)
            if near_landmark else {}
        )
        day_sched_info = (
            _sched.get_rooms_schedule_map(
                campus_id=active_campus.pk if active_campus else None,
                day=detected_day,
                session=detected_session,
                start_period=detected_start_period,
                end_period=detected_end_period,
                target_hour=target_hour,
            )
            if (detected_day is not None and need_room_spatial) else None
        )
        day_sched_by_room = day_sched_info["by_room"] if day_sched_info else {}
        day_sched_label = day_sched_info["day_label"] if day_sched_info else ""

        cool_fallback_pool = []
        room_candidates_count = 0

        for obj in room_qs:
            if not obj.geom:
                continue
            room_candidates_count += 1
            fl = obj.floor
            bld = fl.building if fl else None
            campus = bld.campus if bld else None
            campus_name = campus.name if campus else ""
            floor_name = fl.name or f"Tầng {fl.level}" if fl else ""

            name_norm = _normalize(obj.name)
            desc_norm = _normalize(obj.description)
            score = 0
            env_note = ""

            if is_near_green_filter:
                sp_check = spatial_map.get(obj.pk) or {}
                if not (sp_check.get("near_green") or sp_check.get("tree_count", 0) >= 3):
                    continue

            if is_hot_room_query:
                hour_eval = _resolve_climate_hour(default_daytime=13.5, prefer_peak_heat=True)
                pred = _env.predict_room_environment(obj, target_hour=hour_eval, spatial=spatial_map.get(obj.pk))
                spatial_info = pred.get("spatial") or {}
                t = pred.get("temperature", 30.0)

                if temp_min is not None and t < temp_min:
                    continue
                if temp_max is not None and t > temp_max:
                    continue
                if temp_min is None and t < 31.0:
                    continue

                score = 3200 + int(round((t - 20.0) * 100))
                env_note = f"🔥 Oi bức ({t}°C lúc {pred['time_label']} · {spatial_info.get('tier_label', '')} · Cần bật điều hòa/quạt)"
                if day_sched_info:
                    r_entries = day_sched_by_room.get(obj.pk, [])
                    if r_entries:
                        e0 = r_entries[0]
                        cls_tag = e0.get("class_code") or e0.get("course_name") or "Lớp học"
                        score += 250
                        env_note += f" · 📖 Có lớp {cls_tag} ({day_sched_label} {e0['periods']})"
                    else:
                        env_note += f" · 🚪 Trống lịch ({day_sched_label})"

            elif is_cool_query or is_ideal_study_query:
                hour_eval = _resolve_climate_hour(default_daytime=10.0, prefer_peak_heat=False)
                pred = _env.predict_room_environment(obj, target_hour=hour_eval, spatial=spatial_map.get(obj.pk))
                eval_info = pred.get("evaluation") or {}
                spatial_info = pred.get("spatial") or {}
                t = pred.get("temperature", 30.0)
                lux = pred.get("light_intensity", 500)
                sc = eval_info.get("score") or 0
                badge = eval_info.get("badge", "🌟 Mát mẻ")
                status_level = eval_info.get("status_level", "normal")

                if temp_max is not None and t > temp_max:
                    continue
                if temp_min is not None and t < temp_min:
                    continue

                if is_ideal_study_query:
                    raw_sc = 3200 + int((35.0 - t) * 50) + sc + (200 if 350 <= lux <= 850 else 0)
                    note_str = f"{badge} (Điểm: {sc}/100 · {t}°C lúc {pred['time_label']} · {int(lux)} Lux · {spatial_info.get('tier_label', '')})"
                else:
                    raw_sc = 3000 + int((35.0 - t) * 60) + sc
                    note_str = f"{badge} ({t}°C lúc {pred['time_label']} · {spatial_info.get('tier_label', '')})"

                if day_sched_info:
                    r_entries = day_sched_by_room.get(obj.pk, [])
                    if r_entries:
                        e0 = r_entries[0]
                        cls_tag = e0.get("class_code") or e0.get("course_name") or "Lớp học"
                        note_str += f" · 📖 Có lớp {cls_tag} ({day_sched_label} {e0['periods']})"
                    else:
                        raw_sc += 60
                        note_str += f" · 🚪 Đang trống ({day_sched_label})"

                if temp_max is None and status_level == "warning" and t >= 32.5:
                    cool_fallback_pool.append((raw_sc, obj, campus_name, campus, bld, fl, floor_name, note_str))
                    continue
                score = raw_sc
                env_note = note_str

            elif is_dim_room_query:
                hour_eval = _resolve_climate_hour(default_daytime=10.0, prefer_peak_heat=False)
                pred = _env.predict_room_environment(obj, target_hour=hour_eval, spatial=spatial_map.get(obj.pk))
                lux = pred.get("light_intensity", 0)
                t = pred.get("temperature", 30.0)
                if lux < 350:
                    score = 2800 + max(0, 380 - int(lux))
                    env_note = f"💡 Thiếu sáng tự nhiên ({int(lux)} Lux lúc {pred['time_label']} < chuẩn 350 Lux · {t}°C · Cần bật đèn)"

            elif is_bright_query:
                hour_eval = _resolve_climate_hour(default_daytime=10.0, prefer_peak_heat=False)
                pred = _env.predict_room_environment(obj, target_hour=hour_eval, spatial=spatial_map.get(obj.pk))
                lux = pred.get("light_intensity", 0)
                t = pred.get("temperature", 30.0)
                if 300 <= lux <= 1500:
                    score = 2600 + min(400, int(lux) // 3)
                    env_note = f"☀️ Đủ sáng tự nhiên ({int(lux)} Lux lúc {pred['time_label']} · {t}°C · Chuẩn học tập)"

            elif is_near_green_filter:
                sp_info = spatial_map.get(obj.pk) or {}
                score = 2900 + int(sp_info.get("effective_tree_count", 0) * 50) + (150 if sp_info.get("near_green") else 0)
                env_note = f"🌿 Gần không gian xanh ({sp_info.get('tree_count', 0)} cây bóng mát · {sp_info.get('tier_label', '')})"

            elif detected_room_type and obj.room_type == detected_room_type or (
                detected_room_type == 'classroom' and obj.room_type in ('classroom', 'lab')
            ):
                score = 2000
                if target_phrase:
                    m_sc = match_entity(target_phrase, target_words, name_norm, desc_norm)
                    if m_sc == 0 and not near_landmark:
                        score = 0
                    else:
                        score += m_sc
            elif target_phrase:
                score = match_entity(target_phrase, target_words, name_norm, desc_norm)
            elif near_landmark and obj.pk in lm_room_dists:
                if near_landmark.get("type") == "room" and _normalize(near_landmark["name"]) == name_norm:
                    continue
                score = 2000
            elif not has_specific_filter:
                score = 400

            if score > 0:
                if near_landmark and obj.pk in lm_room_dists:
                    d_m = lm_room_dists[obj.pk]
                    # Tránh trả lại chính phòng làm mốc (VD: tìm 'phòng gần A201' thì ẩn chính A201 nếu đang tìm lân cận)
                    if near_landmark.get("type") == "room" and _normalize(near_landmark["name"]) == name_norm:
                        continue
                    score += max(0, 900 - int(d_m * 12))
                    dist_lbl = f"📍 Ngay tại {near_landmark['name']}" if d_m <= 1.0 else f"📍 Cách {near_landmark['name']} {d_m:.0f}m"
                    env_note = f"{dist_lbl} · {env_note}" if env_note else dist_lbl

                if not is_hot_room_query:
                    if matched_campus and campus == matched_campus:
                        score += 200
                    elif active_campus and campus == active_campus:
                        score += 150
                    if matched_building and bld == matched_building:
                        score += 100
                    if detected_level is not None and fl and fl.level == detected_level:
                        score += 200

                results.append({
                    "type": "room", "label": item_label, "icon": "🚻" if obj.room_type == "wc" else "🚪",
                    "id": obj.pk, "name": obj.name,
                    "campus": campus_name, "campus_pk": campus.pk if campus else None,
                    "building_id": bld.pk if bld else None,
                    "building_name": bld.name if bld else "",
                    "floor_id": fl.pk if fl else None,
                    "floor_name": floor_name,
                    "room_type": obj.room_type,
                    "room_type_label": ROOM_TYPE_LABELS.get(obj.room_type, obj.room_type),
                    "env_note": env_note,
                    "lat": obj.geom.y, "lng": obj.geom.x, "_score": score,
                    "images": [
                        obj.image_1.name if obj.image_1 else None,
                        obj.image_2.name if obj.image_2 else None,
                        obj.image_3.name if obj.image_3 else None,
                    ],
                })

        # Fallback an toàn cho truy vấn phòng mát lúc nắng đỉnh điểm (khi mọi phòng tầng cao đều >32.5°C)
        if (is_cool_query or is_ideal_study_query) and not any(r["type"] == "room" for r in results) and cool_fallback_pool:
            cool_fallback_pool.sort(key=lambda x: -x[0])
            for raw_sc, obj, campus_name, campus, bld, fl, floor_name, note_str in cool_fallback_pool[:5]:
                results.append({
                    "type": "room", "label": item_label, "icon": "🚪",
                    "id": obj.pk, "name": obj.name,
                    "campus": campus_name, "campus_pk": campus.pk if campus else None,
                    "building_id": bld.pk if bld else None,
                    "building_name": bld.name if bld else "",
                    "floor_id": fl.pk if fl else None,
                    "floor_name": floor_name,
                    "room_type": obj.room_type,
                    "room_type_label": ROOM_TYPE_LABELS.get(obj.room_type, obj.room_type),
                    "env_note": note_str,
                    "lat": obj.geom.y, "lng": obj.geom.x, "_score": raw_sc,
                    "images": [
                        obj.image_1.name if obj.image_1 else None,
                        obj.image_2.name if obj.image_2 else None,
                        obj.image_3.name if obj.image_3 else None,
                    ],
                })

        if is_hot_room_query and room_candidates_count > 0 and not any(r["type"] == "room" for r in results):
            h_eval = _resolve_climate_hour(default_daytime=13.5, prefer_peak_heat=True)
            hh_e, mm_e = int(h_eval) % 24, int(round((h_eval % 1) * 60)) % 60
            empty_climate_hint = f"Lúc {hh_e:02d}:{mm_e:02d} tất cả phòng đều mát mẻ (dưới ngưỡng nóng), không có phòng nào bị oi bức"

    # Nếu là một trong các tìm kiếm chuyên sâu, chỉ tập trung hiển thị đối tượng của truy vấn đó
    suppress_outdoor = (
        is_room_intent or is_schedule_query or is_free_room_query or is_occupied_climate_query or
        is_cool_query or is_hot_room_query or is_bright_query or is_dim_room_query or is_ideal_study_query or
        is_shade_query or is_tree_care_query or is_heat_island_query or is_shaded_parking_query or
        is_outdoor_rest_query or is_green_access_query or is_near_green_filter or
        is_high_green_query or is_low_green_query or is_general_green_density_query
    ) and not (
        (is_tree_query and not is_tree_care_query) or
        (is_parking_query and not is_heat_island_query and not is_shaded_parking_query) or
        (is_green_query and not (is_high_green_query or is_low_green_query or is_general_green_density_query or is_outdoor_rest_query))
    )

    # ════════════════════════════════════════════════════
    # 2. BÃI XE (PARKING)
    # ════════════════════════════════════════════════════
    if not suppress_outdoor and not is_heat_island_query and not is_shaded_parking_query:
        park_qs = ParkingArea.objects.select_related("campus")
        if active_campus:
            park_qs = park_qs.filter(campus=active_campus)
        lm_park_dists = (
            _env.compute_entity_distances("parking", near_landmark["geom_wkt"], campus_id=active_campus.pk if active_campus else None)
            if near_landmark else {}
        )

        for obj in park_qs:
            if not obj.geom:
                continue
            c = obj.geom.centroid
            campus_name = obj.campus.name if obj.campus else ""
            name_norm = _normalize(obj.name)
            desc_norm = _normalize(obj.description)
            score = 0
            env_note = ""
            if target_phrase:
                score = match_entity(target_phrase, target_words, name_norm, desc_norm)
            elif is_parking_query:
                score = 2000
            elif not has_specific_filter:
                score = 500

            if score > 0:
                if near_landmark and obj.pk in lm_park_dists:
                    dm = lm_park_dists[obj.pk]
                    score += max(0, 900 - int(dm * 10))
                    env_note = f"📍 Sát cạnh {near_landmark['name']}" if dm <= 2.0 else f"📍 Cách {near_landmark['name']} {dm:.0f}m"
                if active_campus and obj.campus == active_campus:
                    score += 200
                results.append({
                    "type": "parking", "label": "Bãi xe", "icon": "🅿️",
                    "id": obj.pk, "name": obj.name,
                    "campus": campus_name, "campus_pk": obj.campus_id,
                    "capacity": obj.capacity,
                    "description": obj.description,
                    "env_note": env_note,
                    "lat": c.y, "lng": c.x, "_score": score,
                    "images": [
                        obj.image_1.name if obj.image_1 else None,
                        obj.image_2.name if obj.image_2 else None,
                        obj.image_3.name if obj.image_3 else None,
                    ],
                })

    # ════════════════════════════════════════════════════
    # 3. CÂY XANH (TREE)
    # ════════════════════════════════════════════════════
    if not suppress_outdoor and not is_tree_care_query and not is_shade_query and not is_outdoor_rest_query:
        tree_qs = Tree.objects.select_related("campus")
        if active_campus:
            tree_qs = tree_qs.filter(campus=active_campus)
        lm_tree_dists = (
            _env.compute_entity_distances("tree", near_landmark["geom_wkt"], campus_id=active_campus.pk if active_campus else None)
            if near_landmark else {}
        )

        for obj in tree_qs:
            if not obj.geom:
                continue
            campus_name = obj.campus.name if obj.campus else ""
            spec_norm = _normalize(obj.species)
            desc_norm = _normalize(obj.description)
            score = 0
            env_note = ""

            tree_target = target_phrase
            if tree_target.startswith("cay "):
                tree_target_core = tree_target[4:].strip()
            else:
                tree_target_core = tree_target

            if tree_target:
                score = match_entity(tree_target, target_words, spec_norm, desc_norm)
                if score == 0 and tree_target_core:
                    score = match_entity(tree_target_core, set(tree_target_core.split()), spec_norm, desc_norm)
            elif is_tree_query:
                score = 2000
            elif not has_specific_filter:
                score = 500

            if score > 0:
                if near_landmark and obj.pk in lm_tree_dists:
                    dm = lm_tree_dists[obj.pk]
                    score += max(0, 800 - int(dm * 10))
                    env_note = f"📍 Cách {near_landmark['name']} {dm:.0f}m"
                if active_campus and obj.campus == active_campus:
                    score += 200
                results.append({
                    "type": "tree", "label": "Cây xanh", "icon": "🌳",
                    "id": obj.pk, "name": obj.species or "Cây xanh",
                    "campus": campus_name, "campus_pk": obj.campus_id,
                    "health": HEALTH.get(obj.health_status, obj.health_status),
                    "description": obj.description,
                    "env_note": env_note,
                    "lat": obj.geom.y, "lng": obj.geom.x, "_score": score,
                    "images": [
                        obj.image_1.name if obj.image_1 else None,
                        obj.image_2.name if obj.image_2 else None,
                        obj.image_3.name if obj.image_3 else None,
                    ],
                })

    # ════════════════════════════════════════════════════
    # 4. MẢNG XANH (GREEN) & PHÂN TÍCH MẬT ĐỘ PHỦ XANH KHOA HỌC
    # ════════════════════════════════════════════════════
    if is_high_green_query or is_low_green_query or is_general_green_density_query:
        green_analysis = _env.analyze_green_canopy_density(campus_id=active_campus.pk if active_campus else None)
        for g in green_analysis:
            tier = g["tier"]
            include = False
            if is_high_green_query and tier == "Cao":
                include = True
                score = 3800 + g["tree_count"] * 20
            elif is_low_green_query and tier == "Thấp":
                include = True
                score = 3800 + int(g["area_sqm"])
            elif is_general_green_density_query:
                include = True
                score = 3700 if tier == "Cao" else (3500 if tier == "Trung bình" else 3300)

            if include:
                env_note = f"{g['badge']}: {g['tree_count']} cây · {g['area_sqm']} m² ({g['tier_label']})"
                if g.get("geojson"):
                    highlight_polygons.append({
                        "id": g["id"],
                        "name": g["name"],
                        "tier": tier,
                        "tree_count": g["tree_count"],
                        "area_sqm": g["area_sqm"],
                        "color": g["color"],
                        "geojson": g["geojson"],
                        "lat": g["lat"],
                        "lng": g["lng"],
                        "description": f"{env_note}. {g['advice']}",
                    })
                results.append({
                    "type": "green", "label": "Mảng xanh", "icon": "🌿",
                    "id": g["id"], "name": g["name"],
                    "campus": g["campus"], "campus_pk": g["campus_pk"],
                    "lat": g["lat"], "lng": g["lng"],
                    "detail_type": GREEN_LABELS.get(g["type"], g["type"]),
                    "description": g["advice"],
                    "env_note": env_note,
                    "geojson": g["geojson"],
                    "_score": score,
                })

    elif (not suppress_outdoor or is_thirsty_query) and not is_outdoor_rest_query:
        green_qs = GreenArea.objects.select_related("campus")
        if active_campus:
            green_qs = green_qs.filter(campus=active_campus)
        lm_green_dists = (
            _env.compute_entity_distances("green", near_landmark["geom_wkt"], campus_id=active_campus.pk if active_campus else None)
            if near_landmark else {}
        )

        for obj in green_qs:
            if not obj.geom:
                continue
            c = obj.geom.centroid
            campus_name = obj.campus.name if obj.campus else ""
            name_norm = _normalize(obj.name)
            desc_norm = _normalize(obj.description)
            score = 0
            env_note = ""

            if is_thirsty_query:
                thirst_hour = _resolve_climate_hour(default_daytime=13.5, prefer_peak_heat=True)
                pred_g = _env.predict_green_environment(obj, target_hour=thirst_hour)
                eval_info = pred_g.get("evaluation") or {}
                is_str = bool(eval_info.get("is_stressed"))
                score = (3100 + int(pred_g["temperature"] * 20)) if is_str else 2200
                env_note = (
                    f"{eval_info.get('badge', 'Cảnh báo')} "
                    f"({pred_g['temperature']}°C · Độ ẩm {pred_g['humidity']}% lúc {pred_g['time_label']})"
                )
            elif detected_green_type and obj.type == detected_green_type:
                score = 2000
                if target_phrase:
                    score += match_entity(target_phrase, target_words, name_norm, desc_norm)
            elif target_phrase:
                score = match_entity(target_phrase, target_words, name_norm, desc_norm)
            elif is_green_query:
                score = 1800
            elif not has_specific_filter:
                score = 500

            if score > 0:
                if near_landmark and obj.pk in lm_green_dists:
                    dm = lm_green_dists[obj.pk]
                    score += max(0, 800 - int(dm * 10))
                    dist_tag = f"📍 Cách {near_landmark['name']} {dm:.0f}m"
                    env_note = f"{dist_tag} · {env_note}" if env_note else dist_tag
                if active_campus and obj.campus == active_campus:
                    score += 200
                results.append({
                    "type": "green", "label": "Mảng xanh", "icon": "🌿",
                    "id": obj.pk, "name": obj.name,
                    "campus": campus_name, "campus_pk": obj.campus_id,
                    "lat": c.y, "lng": c.x,
                    "detail_type": GREEN_LABELS.get(obj.type, obj.type),
                    "description": obj.description,
                    "env_note": env_note,
                    "_score": score,
                    "images": [
                        obj.image_1.name if obj.image_1 else None,
                        obj.image_2.name if obj.image_2 else None,
                        obj.image_3.name if obj.image_3 else None,
                    ],
                })

    # ════════════════════════════════════════════════════
    # 5. TÒA NHÀ (BUILDING)
    # ════════════════════════════════════════════════════
    show_matched_building_card = bool(
        matched_building
        and not has_building_proximity
        and not is_free_room_query
        and not is_occupied_climate_query
        and not is_green_access_query
    )
    if (not suppress_outdoor and not is_green_access_query) or show_matched_building_card:
        bld_candidates = Building.objects.select_related("campus")
        if active_campus:
            bld_candidates = bld_candidates.filter(campus=active_campus)

        for obj in bld_candidates:
            if not obj.geom:
                continue
            c = obj.geom.centroid
            campus_name = obj.campus.name if obj.campus else ""
            name_norm = _normalize(obj.name)
            score = 0
            if matched_building and obj == matched_building:
                if show_matched_building_card:
                    score = 2200 if (not target_phrase and not is_room_intent and not is_cool_query and not is_hot_room_query) else 1400
            elif not suppress_outdoor and target_phrase:
                score = match_entity(target_phrase, target_words, name_norm)
            elif not suppress_outdoor and not has_specific_filter:
                score = 600

            if score > 0:
                if active_campus and obj.campus == active_campus:
                    score += 200
                results.append({
                    "type": "building", "label": "Tòa nhà", "icon": "🏢",
                    "id": obj.pk, "name": obj.name,
                    "campus": campus_name, "campus_pk": obj.campus_id,
                    "lat": c.y, "lng": c.x, "_score": score,
                    "images": [
                        obj.image_1.name if obj.image_1 else None,
                        obj.image_2.name if obj.image_2 else None,
                        obj.image_3.name if obj.image_3 else None,
                    ],
                })

    # ════════════════════════════════════════════════════
    # 6. TẦNG (FLOOR)
    # ════════════════════════════════════════════════════
    if detected_level is not None and not is_free_room_query and not is_occupied_climate_query and not is_cool_query and not is_hot_room_query:
        floor_qs = Floor.objects.select_related("building__campus")
        if active_campus:
            floor_qs = floor_qs.filter(building__campus=active_campus)
        if matched_building:
            floor_qs = floor_qs.filter(building=matched_building)
        floor_qs = floor_qs.filter(level=detected_level)

        for obj in floor_qs:
            if not obj.geom:
                continue
            c = obj.geom.centroid
            bld = obj.building
            campus_name = bld.campus.name if bld and bld.campus else ""
            score = 1600 if not target_phrase else 1000
            if active_campus and bld and bld.campus == active_campus:
                score += 200
            if matched_building and bld == matched_building:
                score += 100

            results.append({
                "type": "floor", "label": "Tầng", "icon": "📐",
                "id": obj.pk, "name": obj.name or f"Tầng {obj.level}",
                "campus": campus_name, "campus_pk": bld.campus_id if bld else None,
                "building_id": obj.building_id,
                "building_name": bld.name if bld else "",
                "level": obj.level,
                "lat": c.y, "lng": c.x, "_score": score,
            })

    # ════════════════════════════════════════════════════
    # 7. KHUÔN VIÊN (CAMPUS)
    # ════════════════════════════════════════════════════
    if not suppress_outdoor:
        if matched_campus and not has_specific_filter:
            if matched_campus.geom:
                c = matched_campus.geom.centroid
                results.append({
                    "type": "campus", "label": "Khuôn viên", "icon": "🏫",
                    "id": matched_campus.pk, "name": matched_campus.name, "campus": matched_campus.name,
                    "lat": c.y, "lng": c.x, "_score": 1500,
                    "images": [
                        matched_campus.image_1.name if matched_campus.image_1 else None,
                        matched_campus.image_2.name if matched_campus.image_2 else None,
                        matched_campus.image_3.name if matched_campus.image_3 else None,
                    ],
                })
        elif not has_specific_filter:
            campuses_to_show = [active_campus] if active_campus else Campus.objects.all()
            for obj in campuses_to_show:
                if not obj.geom:
                    continue
                name_norm = _normalize(obj.name)
                score = match_entity(target_phrase, target_words, name_norm) if target_phrase else 0
                if score > 0 or (active_campus and obj == active_campus):
                    c = obj.geom.centroid
                    results.append({
                        "type": "campus", "label": "Khuôn viên", "icon": "🏫",
                        "id": obj.pk, "name": obj.name, "campus": obj.name,
                        "lat": c.y, "lng": c.x, "_score": score or 1200,
                        "images": [
                            obj.image_1.name if obj.image_1 else None,
                            obj.image_2.name if obj.image_2 else None,
                            obj.image_3.name if obj.image_3 else None,
                        ],
                    })

    # ════════════════════════════════════════════════════
    # 8. THỜI KHÓA BIỂU / LỚP HỌC (SCHEDULE)
    # ════════════════════════════════════════════════════
    if matched_campus:
        sched_campus_pk = matched_campus.pk
    elif is_schedule_query:
        sched_campus_pk = None
    else:
        sched_campus_pk = active_campus.pk if active_campus else None

    allow_schedule_lookup = is_schedule_query or not is_smart_spatial_query
    sched_matches = (
        _sched.search_entries(q, campus_id=sched_campus_pk, limit=20, session=detected_session, day=detected_day)
        if allow_schedule_lookup else []
    )
    sched_room_ids = {
        sm["location"]["rooms"][0]["room_id"]
        for sm in sched_matches
        if sm.get("location", {}).get("rooms")
    }
    sched_rooms_map = (
        {r.pk: r for r in Room.objects.filter(pk__in=sched_room_ids).select_related("floor__building__campus")}
        if sched_room_ids else {}
    )
    sched_spatial_map = _env.get_all_rooms_spatial() if sched_room_ids else {}

    for sched_idx, sm in enumerate(sched_matches):
        if detected_session == "sang" and sm.get("start_period", 1) > 6:
            continue
        elif detected_session == "chieu" and sm.get("start_period", 1) < 7:
            continue
        if detected_start_period is not None and detected_end_period is not None:
            if sm.get("start_period", 1) > detected_end_period or sm.get("end_period", 12) < detected_start_period:
                continue

        loc = sm.get("location", {})
        status = loc.get("status", "unmapped")
        warning = loc.get("warning", "")
        if sm.get("is_online"):
            status = "online"
            warning = "Lớp học trực tuyến — Sinh viên vui lòng kiểm tra lớp học trên Microsoft Teams / LMS (không có phòng vật lý trên bản đồ)."

        first_room = loc.get("rooms", [None])[0] if loc.get("rooms") else None
        climate_note = ""
        if first_room and first_room.get("room_id") in sched_rooms_map:
            r_sched_obj = sched_rooms_map[first_room["room_id"]]
            mid_h = _sched.period_midpoint_hour(sm.get("start_period", 1), sm.get("end_period", 3))
            pred_s = _env.predict_room_environment(r_sched_obj, target_hour=mid_h, spatial=sched_spatial_map.get(r_sched_obj.pk))
            t_s = pred_s["temperature"]
            icon_s = "🔥" if t_s >= 31.0 else ("🍃" if t_s <= 29.0 else "🌡️")
            climate_note = f"{icon_s} {t_s}°C"

        is_teach = is_lecturer_query and bool(sm.get("lecturer"))
        sched_label = "Lịch dạy" if is_teach else "Lịch học"
        sched_icon = "👨‍🏫" if is_teach else "📖"
        if is_teach:
            item_name = f"{sm['lecturer']}: {sm['course_name']}"
        else:
            item_name = f"{sm['class_code']}: {sm['course_name']}" if sm.get("class_code") else sm["course_name"]

        score = 2400 if sm.get("running") else 1700
        if is_schedule_query:
            score += 1500
        if is_teach:
            score += 200
        if active_campus and sm.get("campus_pk") == active_campus.pk:
            score += 300
        score += max(0, 60 - sched_idx)

        class_campus = None
        if sm.get("campus_pk"):
            class_campus = Campus.objects.filter(pk=sm["campus_pk"]).first()
        elif active_campus:
            class_campus = active_campus

        campus_centroid = class_campus.geom.centroid if (class_campus and class_campus.geom) else None
        def_lat = first_room["lat"] if first_room else (campus_centroid.y if campus_centroid else None)
        def_lng = first_room["lng"] if first_room else (campus_centroid.x if campus_centroid else None)
        results.append({
            "type": "schedule", "label": sched_label, "icon": sched_icon,
            "id": sm["id"],
            "name": item_name,
            "class_code": sm.get("class_code", ""),
            "course_name": sm.get("course_name", ""),
            "course_code": sm.get("course_code", ""),
            "lecturer": sm.get("lecturer", ""),
            "periods": sm.get("periods", ""),
            "time_range": sm.get("time_range", ""),
            "day_label": sm.get("day_label", ""),
            "room_code": sm.get("room_code", ""),
            "is_online": sm.get("is_online", False),
            "location_status": status,
            "warning": warning,
            "running": sm.get("running", False),
            "climate_note": climate_note,
            "campus": sm.get("campus_name", ""),
            "campus_pk": sm.get("campus_pk"),
            "building_id": first_room["building_id"] if first_room else None,
            "building_name": first_room["building_name"] if first_room else None,
            "floor_id": first_room["floor_id"] if first_room else None,
            "floor_name": first_room["floor_name"] if first_room else None,
            "room_id": first_room["room_id"] if first_room else None,
            "lat": def_lat,
            "lng": def_lng,
            "_score": score,
        })

    # ── Sắp xếp theo điểm relevance giảm dần, sau đó theo tên A-Z ──
    results.sort(key=lambda x: (-x.get("_score", 0), x.get("name", "")))

    # Giới hạn tối đa kết quả (hỗ trợ Top-K cực trị như 'mát nhất', 'top 5')
    max_items = top_k_limit if top_k_limit is not None else 25
    results = results[:max_items]

    for r in results:
        r.pop("_score", None)

    # ── Gợi ý lọc ──
    hints = []
    _SESSION_NAMES = {"sang": "Buổi sáng", "trua": "Buổi trưa", "chieu": "Buổi chiều", "toi": "Buổi tối"}
    day_name_hint = _sched.DAY_LABELS.get(detected_day, "") if detected_day is not None else ""
    time_parts = []
    if day_name_hint and not is_free_room_query and not is_occupied_climate_query and not is_schedule_query:
        time_parts.append(day_name_hint)
    if target_hour_label:
        time_parts.append(f"lúc {target_hour_label}")
    elif detected_start_period is not None:
        p_lbl = f"Tiết {detected_start_period}" if detected_start_period == detected_end_period else f"Tiết {detected_start_period}-{detected_end_period}"
        time_parts.append(f"{p_lbl} (~{int(period_eval_hour or 10):02d}:{int(round(((period_eval_hour or 10) % 1) * 60)):02d})")
    elif detected_session in _SESSION_NAMES:
        h_s = _resolve_climate_hour()
        time_parts.append(f"{_SESSION_NAMES[detected_session]} (dự báo {int(h_s):02d}:{int(round((h_s % 1) * 60)):02d})")
    resolved_time_desc = " · ".join(time_parts)

    if active_campus and not matched_campus:
        hints.append(f"Cơ sở: {active_campus.name}")
    elif matched_campus:
        hints.append(f"Cơ sở: {matched_campus.name}")
    if matched_building and not has_building_proximity:
        hints.append(f"Tòa nhà: {matched_building.name}")
    elif matched_building and is_shade_query:
        hints.append(f"Tòa nhà: {matched_building.name}")
    if detected_room_type:
        hints.append(f"Loại phòng: {ROOM_TYPE_LABELS.get(detected_room_type, detected_room_type)}")
    if detected_level is not None:
        hints.append(f"Tầng {detected_level}")
    elif detected_level_mode == "low":
        hints.append("Tầng thấp (Tầng 1–2)")
    elif detected_level_mode == "high":
        hints.append("Tầng cao (Tầng ≥ 4)")

    if near_landmark and not is_shade_query:
        hints.append(f"📍 Lân cận: {near_landmark['name']}")
    elif is_near_green_filter:
        hints.append("🌿 Lân cận không gian xanh (≤ 30m)")

    if temp_max is not None:
        hints.append(f"Nhiệt độ ≤ {temp_max}°C")
    if temp_min is not None:
        hints.append(f"Nhiệt độ ≥ {temp_min}°C")

    if empty_climate_hint:
        hints.append(empty_climate_hint)
    elif is_occupied_climate_query and occupied_climate_meta:
        fb_note = " · Theo TKB học kỳ" if occupied_climate_meta.get("using_semester_fallback") else ""
        mode_lbl = "Phòng đang có lịch học thoáng mát" if (is_cool_query and not is_hot_room_query and 'dieu hoa' not in q_norm) else "Lớp học ở phòng nhiệt độ cao (Cần điều hòa)"
        hints.append(f"{mode_lbl} · {occupied_climate_meta['day_label']}{(' · ' + resolved_time_desc) if resolved_time_desc else ''}{fb_note}")
    elif is_shaded_parking_query:
        hints.append(f"Bãi gửi xe râm mát{(' · ' + resolved_time_desc) if resolved_time_desc else ''}")
    elif is_outdoor_rest_query:
        hints.append(f"Không gian xanh nghỉ ngơi / học nhóm ngoài trời{(' · ' + resolved_time_desc) if resolved_time_desc else ''}")
    elif is_green_access_query:
        prefer_far = not ('gan' in q_norm and 'xa' not in q_norm and 'thieu' not in q_norm)
        hints.append("Phân tích khoảng cách xa mảng xanh nhất (3D GIS)" if prefer_far else "Phân tích vị trí gần mảng xanh nhất (3D GIS)")
    elif is_free_room_query and free_rooms_group:
        extra_desc = ""
        if is_cool_query:
            extra_desc = " · Thoáng mát"
        elif is_hot_room_query:
            extra_desc = " · Nhiệt độ cao"
        elif is_dim_room_query:
            extra_desc = " · Thiếu sáng"
        elif is_bright_query:
            extra_desc = " · Đủ sáng"
        fb_free = " · Theo TKB học kỳ" if free_rooms_group.get("using_semester_fallback") else ""
        type_prefix = "Phòng học trống" if target_room_type == 'classroom' else ("Phòng thực hành trống" if target_room_type == 'lab' else "Phòng trống")
        hints.append(f"{type_prefix}{extra_desc} ({free_rooms_group['session_label']} - {free_rooms_group['day_label']}){fb_free}")
    elif is_ideal_study_query:
        hints.append(f"Phòng học thoáng mát & Đủ sáng tự nhiên{(' · ' + resolved_time_desc) if resolved_time_desc else ''}")
    elif is_cool_query:
        if resolved_time_desc:
            hints.append(f"Dự báo vi khí hậu thoáng mát {resolved_time_desc}")
        else:
            hints.append("Không gian thoáng mát & Vi khí hậu tốt")
    elif is_hot_room_query:
        room_title = "Phòng học" if (detected_room_type == 'classroom' or any(k in q_norm for k in ['phong hoc', 'lop hoc', 'giang duong'])) else (
            "Phòng thực hành" if (detected_room_type == 'lab' or any(k in q_norm for k in ['thuc hanh', 'lab'])) else (
                "Văn phòng" if (detected_room_type == 'office' or any(k in q_norm for k in ['van phong', 'phong lam viec'])) else "Phòng"
            )
        )
        if resolved_time_desc:
            hints.append(f"{room_title} nhiệt độ cao {resolved_time_desc} (Cần điều hòa / quạt)")
        else:
            hints.append(f"{room_title} nhiệt độ cao (Cần điều hòa / quạt)")
    elif is_dim_room_query:
        hints.append(f"Phòng thiếu ánh sáng tự nhiên{(' · ' + resolved_time_desc) if resolved_time_desc else ''} (Cần bật đèn)")

    if is_shade_query:
        if near_name:
            hints.append(f"Bóng mát gần {near_name} (Bán kính {int(detected_radius)}m)")
        else:
            hints.append(f"Hành lang bóng mát (Bán kính {int(detected_radius)}m)")
    if is_tree_care_query:
        hints.append("Cây xanh cần chăm sóc / Cắt tỉa an toàn")
    if is_heat_island_query:
        hints.append("Vị trí hấp thụ nhiệt cao / Nắng nóng")
    if is_bright_query and not is_ideal_study_query and not is_free_room_query:
        hints.append(f"Phòng học đủ ánh sáng tự nhiên{(' · ' + resolved_time_desc) if resolved_time_desc else ''}")
    if is_thirsty_query:
        hints.append(f"Mảng xanh cần tưới / Nguy cơ khô hạn{(' · ' + resolved_time_desc) if resolved_time_desc else ''}")
    if is_high_green_query:
        hints.append("Mật độ phủ xanh cao (Nhiều bóng mát)")
    elif is_low_green_query:
        hints.append("Mật độ phủ xanh thấp (Cần trồng thêm cây)")
    elif is_general_green_density_query:
        hints.append("Phân loại mật độ phủ xanh toàn cơ sở")
    if detected_green_type:
        hints.append(f"Mảng xanh: {GREEN_LABELS.get(detected_green_type, detected_green_type)}")
    if is_parking_query and not is_heat_island_query and not is_shaded_parking_query:
        hints.append("Bãi xe")
    if is_tree_query and not is_tree_care_query:
        hints.append("Cây xanh")
    if sched_matches:
        if is_lecturer_query:
            first_l = next((sm.get("lecturer") for sm in sched_matches if sm.get("lecturer")), "")
            l_info = f": {first_l}" if first_l else ""
            d_info = f" · {sched_matches[0].get('day_label')}" if detected_day else ""
            hints.append(f"👨‍🏫 Lịch dạy{l_info}{d_info} ({len(sched_matches)} buổi)")
        elif is_schedule_query:
            hints.append(f"TKB liên cơ sở ({len(sched_matches)} lớp)")
        else:
            hints.append(f"TKB ({len(sched_matches)} lớp)")
    elif is_lecturer_query:
        hints.append("👨‍🏫 Lịch dạy: Không tìm thấy lịch dạy phù hợp")

    if top_k_limit is not None and results:
        hints.append(f"Top {len(results)} phù hợp nhất")

    hint_str = " · ".join(hints) if hints else ""
    resp_data = {"results": results, "hint": hint_str}
    if free_rooms_group:
        resp_data["free_rooms_group"] = free_rooms_group
    if highlight_polygons:
        resp_data["highlight_polygons"] = highlight_polygons
    return JsonResponse(resp_data)



# ─────────────────────────────────────────────────────────────────
# THỐNG KÊ KHÔNG GIAN XANH — Green Space Analytics API
# Tính diện tích chính xác bằng cách chuyển hệ tọa độ sang UTM 48N
# (EPSG:32648) phù hợp Việt Nam trước khi gọi hàm tính diện tích
# của PostGIS, đơn vị kết quả: mét vuông (m²).
# ─────────────────────────────────────────────────────────────────

from django.contrib.gis.db.models.functions import Area, Transform
from django.db.models import Sum as _Sum


def _total_area_m2(qs, geom_field="geom"):
    """Tổng diện tích (m²) của queryset sau khi chuyển sang EPSG:32648."""
    result = qs.annotate(
        area_m2=Area(Transform(geom_field, 32648))
    ).aggregate(total=_Sum("area_m2"))
    val = result.get("total")
    if val is None:
        return 0.0
    # Area() trả về đối tượng có thuộc tính .sq_m (mét vuông)
    return float(val.sq_m) if hasattr(val, "sq_m") else float(val)


def _pct(part, total):
    if total <= 0:
        return 0.0
    return round(part / total * 100, 2)


def green_space_stats(request):
    """
    GET /api/thong-ke-xanh/?campus_id=<pk>

    Trả về JSON thống kê diện tích khuôn viên / mảng xanh / tòa nhà.
    Nếu không truyền campus_id thì thống kê tổng hợp tất cả cơ sở.
    """
    campus_id = request.GET.get("campus_id")

    if campus_id:
        campus_qs   = Campus.objects.filter(pk=campus_id)
        building_qs = Building.objects.filter(campus_id=campus_id)
        green_qs    = GreenArea.objects.filter(campus_id=campus_id)
        tree_qs     = Tree.objects.filter(campus_id=campus_id)
    else:
        campus_qs   = Campus.objects.all()
        building_qs = Building.objects.all()
        green_qs    = GreenArea.objects.all()
        tree_qs     = Tree.objects.all()

    campus_area   = _total_area_m2(campus_qs)
    building_area = _total_area_m2(building_qs)
    green_area    = _total_area_m2(green_qs)
    yard_area     = max(0.0, campus_area - building_area - green_area)

    green_pct    = _pct(green_area,    campus_area)
    building_pct = _pct(building_area, campus_area)
    yard_pct     = _pct(yard_area,     campus_area)

    # Thống kê số lượng cây xanh
    total_trees = tree_qs.count()
    good_trees  = tree_qs.filter(health_status="good").count()
    care_trees  = tree_qs.filter(health_status="needs_care").count()

    # Đánh giá tự động theo ngưỡng 30%
    threshold_good = 30
    threshold_warn = 15
    if green_pct >= threshold_good:
        evaluation = "✅ Tỷ lệ không gian xanh đạt chuẩn (≥ 30%)"
        eval_level = "good"
    elif green_pct >= threshold_warn:
        evaluation = "⚠️ Tỷ lệ khá thấp, cần bổ sung thêm mảng xanh"
        eval_level = "warning"
    else:
        evaluation = "🔴 Tỷ lệ thấp, cần quy hoạch bổ sung không gian xanh"
        eval_level = "bad"

    # Chi tiết từng cơ sở
    campuses_data = []
    for c in campus_qs.order_by("name"):
        ca = _total_area_m2(Campus.objects.filter(pk=c.pk))
        ba = _total_area_m2(Building.objects.filter(campus=c))
        ga = _total_area_m2(GreenArea.objects.filter(campus=c))
        ya = max(0.0, ca - ba - ga)
        c_trees = Tree.objects.filter(campus=c)
        campuses_data.append({
            "id":           c.pk,
            "name":         c.name,
            "campus_area":  round(ca, 2),
            "green_area":   round(ga, 2),
            "building_area":round(ba, 2),
            "yard_area":    round(ya, 2),
            "green_pct":    _pct(ga, ca),
            "building_pct": _pct(ba, ca),
            "yard_pct":     _pct(ya, ca),
            "trees": {
                "total": c_trees.count(),
                "good": c_trees.filter(health_status="good").count(),
                "needs_care": c_trees.filter(health_status="needs_care").count(),
            },
        })

    return JsonResponse({
        "campus_area":   round(campus_area, 2),
        "green_area":    round(green_area, 2),
        "building_area": round(building_area, 2),
        "yard_area":     round(yard_area, 2),
        "green_pct":     green_pct,
        "building_pct":  building_pct,
        "yard_pct":      yard_pct,
        "evaluation":    evaluation,
        "eval_level":    eval_level,
        "trees": {
            "total": total_trees,
            "good": good_trees,
            "needs_care": care_trees,
        },
        "campuses":      campuses_data,
    })


@require_GET
def green_accessibility(request):
    """Analyze each building's nearest green polygon, including floor elevation."""
    campus_id = request.GET.get("campus_id")
    if not campus_id:
        return JsonResponse({"error": "Chọn một cơ sở để phân tích."}, status=400)

    campus = get_object_or_404(Campus, pk=campus_id)
    try:
        floor_height = float(request.GET.get("floor_height_m", "3.5"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Chiều cao tầng phải là một số hợp lệ."}, status=400)
    if not 2 <= floor_height <= 6:
        return JsonResponse({"error": "Chiều cao tầng ước tính phải từ 2 đến 6 mét."}, status=400)

    building_id = request.GET.get("building_id", "")
    floor_id = request.GET.get("floor_id", "")
    room_id = request.GET.get("room_id", "")
    selected_floor = None
    selected_room = None

    if room_id:
        selected_room = get_object_or_404(
            Room.objects.select_related("floor__building__campus"),
            pk=room_id,
            floor__building__campus=campus,
        )
        selected_floor = selected_room.floor
        building = selected_floor.building
        origins = [(selected_room.geom, selected_room.name, selected_floor.level, building)]
        scope = "room"
    elif floor_id:
        selected_floor = get_object_or_404(
            Floor.objects.select_related("building__campus"),
            pk=floor_id,
            building__campus=campus,
        )
        building = selected_floor.building
        origins = [(selected_floor.geom.centroid, selected_floor.name, selected_floor.level, building)]
        scope = "floor"
    elif building_id:
        building = get_object_or_404(Building.objects.select_related("campus"), pk=building_id, campus=campus)
        origins = [(building.geom.centroid, building.name, 0, building)]
        scope = "building"
    else:
        # For a campus-wide comparison, consistently use each building's footprint
        # center at level 0. Floor and room queries can be run separately above.
        origins = [
            (b.geom.centroid, b.name, 0, b)
            for b in Building.objects.filter(campus=campus).order_by("name")
        ]
        scope = "campus"

    greens = list(GreenArea.objects.filter(campus=campus).only("pk", "name", "type", "geom").order_by("name"))
    has_trees = Tree.objects.filter(campus=campus).exists()
    results = []
    for origin, origin_name, level, building in origins:
        origin_metric = origin.clone()
        if origin_metric.srid != 4326:
            origin_metric.transform(4326)
        origin_metric.transform(32648)

        nearest = None
        nearest_tree = None
        if greens:
            nearest = (
                GreenArea.objects.filter(campus=campus)
                .annotate(
                    distance_m=Distance(
                        Transform("geom", 32648),
                        Value(origin_metric, output_field=PointField(srid=32648)),
                    ),
                    closest_metric=ClosestPoint(
                        Transform("geom", 32648),
                        Value(origin_metric, output_field=PointField(srid=32648)),
                    ),
                )
                .order_by("distance_m", "pk")
                .first()
            )
        if has_trees:
            nearest_tree = (
                Tree.objects.filter(campus=campus)
                .annotate(
                    distance_m=Distance(
                        Transform("geom", 32648),
                        Value(origin_metric, output_field=PointField(srid=32648)),
                    ),
                )
                .order_by("distance_m", "pk")
                .first()
            )

        vertical = max(0, level) * floor_height
        result = {
            "building_id": building.pk,
            "building_name": building.name,
            "source_name": origin_name,
            "floor_level": level,
            "source_coordinates": [origin.y, origin.x],
            "vertical_distance_m": round(vertical, 2),
        }
        if nearest is None:
            result["nearest_green"] = None
        else:
            horizontal = float(nearest.distance_m.m)
            closest = nearest.closest_metric
            closest.transform(4326)
            result["nearest_green"] = {
                "id": nearest.pk,
                "name": nearest.name,
                "type": nearest.type,
                "horizontal_distance_m": round(horizontal, 2),
                "straight_line_3d_m": round((horizontal ** 2 + vertical ** 2) ** 0.5, 2),
                "coordinates": [closest.y, closest.x],
            }
        if nearest_tree is None:
            result["nearest_tree"] = None
        else:
            tree_horizontal = float(nearest_tree.distance_m.m)
            result["nearest_tree"] = {
                "id": nearest_tree.pk,
                "species": nearest_tree.species,
                "health_status": nearest_tree.health_status,
                "horizontal_distance_m": round(tree_horizontal, 2),
                "straight_line_3d_m": round((tree_horizontal ** 2 + vertical ** 2) ** 0.5, 2),
                "coordinates": [nearest_tree.geom.y, nearest_tree.geom.x],
            }
        results.append(result)

    return JsonResponse({
        "campus": {"id": campus.pk, "name": campus.name},
        "scope": scope,
        "floor_height_m": floor_height,
        "results": results,
        "method_note": (
            "Khoảng cách ngang đến mảng xanh được đo từ tâm hình học tòa nhà/tầng hoặc điểm phòng đến ranh vùng; "
            "khoảng cách đến cây được đo tới vị trí gốc cây. Cả hai dùng phép chiếu mét EPSG:32648. "
            "Chiều cao tầng dùng mức ước tính do người dùng chọn; khoảng cách 3D là đường thẳng hình học, "
            "không phải chiều dài lối đi hay thời gian di chuyển. Cây gần nhất không đồng nghĩa có ghế ngồi hoặc bóng mát."
        ),
    })


def not_found_view(request, exception=None):
    return render(request, "404.html", status=404)



# ─────────────────────────────────────────────────────────────────
# CỤM 1 — API DỮ LIỆU MÔI TRƯỜNG (IoT Simulator)
# ─────────────────────────────────────────────────────────────────

from django.db import IntegrityError as _IntegrityError
from django.views.decorators.http import require_POST as _require_POST

from . import environment as _env


@require_GET
def environment_api(request):
    """
    GET /map/api/moi-truong/?kind=room|green_area|campus&id=<pk>
    Trả về chỉ số mới nhất + tối đa 5 bản ghi gần nhất. Không bao giờ trả null.
    """
    kind = request.GET.get("kind", "")
    if kind not in _env.TARGET_FIELD:
        return JsonResponse({"detail": "kind phải là room, green_area hoặc campus."}, status=400)
    try:
        pk = int(request.GET.get("id", ""))
    except (TypeError, ValueError):
        return JsonResponse({"detail": "id không hợp lệ."}, status=400)
    model = {"room": Room, "green_area": GreenArea, "campus": Campus}[kind]
    if not model.objects.filter(pk=pk).exists():
        return JsonResponse({"detail": "Đối tượng không tồn tại hoặc đã bị xóa."}, status=404)
    return JsonResponse(_env.get_environment(kind, pk))


@_require_POST
def environment_tick(request):
    """
    POST /map/api/moi-truong/tick/
    Sinh bản ghi mới cho toàn bộ đối tượng + dọn cửa sổ 5 bản ghi.
    Có chống spam (>= 55s giữa 2 lần). Nhân viên quản trị có thể thêm force=1 để demo.
    """
    force = request.POST.get("force") == "1" and request.user.is_authenticated and can_access_portal(request.user)
    result = None
    for _attempt in range(2):  # thử lại 1 lần nếu đối tượng bị xóa đúng lúc đang sinh
        try:
            result = _env.run_tick(force=force)
            break
        except _IntegrityError:
            continue
    if result is None:
        return JsonResponse({"detail": "Dữ liệu đang thay đổi, vui lòng thử lại."}, status=409)
    return JsonResponse(result)


# ─────────────────────────────────────────────────────────────────
# CỤM 3 & 4: API THỜI KHÓA BIỂU & ĐỒNG BỘ WEBGIS
# ─────────────────────────────────────────────────────────────────

@require_GET
def room_schedule_api(request):
    """
    GET /map/api/tkb/phong/?room_id=<pk>&day=<optional>&time=<optional>
    Trả về trạng thái thời khóa biểu trực tiếp của phòng:
    - Đang có lớp học (kèm tên lớp, môn, giảng viên, tiết)
    - Phòng trống (không có lịch học tại thời điểm này)
    - Chưa có dữ liệu TKB / Phòng không có lịch
    Luôn trả về đầy đủ, không bao giờ null (đáp ứng Cụm 4 Tình huống 1).
    """
    try:
        room_id = int(request.GET.get("room_id", ""))
    except (TypeError, ValueError):
        return JsonResponse({"detail": "room_id không hợp lệ."}, status=400)

    room = Room.objects.select_related("floor__building__campus").filter(pk=room_id).first()
    if not room:
        return JsonResponse({"detail": "Phòng không tồn tại hoặc đã bị xóa."}, status=404)

    day = request.GET.get("day")
    time_str = request.GET.get("time")
    status_data = _sched.get_room_status(room, day=day, time_str=time_str)
    return JsonResponse(status_data)


@require_GET
def occupied_rooms_api(request):
    """
    GET /map/api/tkb/phong-dang-hoc/?campus_id=<pk>&day=<optional>&time=<optional>
    Trả về danh sách {room_id: course_name} đang có tiết học tại thời điểm hiện tại.
    Phục vụ đồng bộ trực quan màu sắc phòng trên bản đồ Leaflet.
    """
    campus_id = request.GET.get("campus_id")
    cid = None
    if campus_id:
        try:
            cid = int(campus_id)
        except (TypeError, ValueError):
            pass
    day = request.GET.get("day")
    time_str = request.GET.get("time")
    occupied_map, ctx = _sched.occupied_room_ids(campus_id=cid, day=day, time_str=time_str)
    return JsonResponse({
        "occupied": occupied_map,
        "when": {
            "date": f"{ctx[0]:%d/%m/%Y}",
            "day": ctx[1],
            "day_label": _sched.DAY_LABELS.get(ctx[1], ""),
            "time": _sched.fmt_min(ctx[2]),
        },
    })
