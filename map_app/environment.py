"""
IoT Simulator — sinh dữ liệu môi trường giả lập có tương quan không gian.

Luồng chính: run_tick()
  1. Khoá advisory (chống nhiều người/nhiều tab sinh trùng cùng lúc).
  2. Chống spam: nếu bản ghi mới nhất < MIN_INTERVAL_SECONDS thì bỏ qua.
  3. Truy vấn PostGIS (ST_DWithin) đếm cây / mảng xanh quanh từng đối tượng.
  4. Sinh nhiệt độ - độ ẩm - ánh sáng theo giờ thực + hiệu chỉnh theo không gian.
  5. bulk_create rồi dọn cửa sổ trượt: mỗi đối tượng chỉ giữ ENV_LOG_WINDOW bản ghi mới nhất.
Tất cả nằm trong 1 transaction => hoặc thành công trọn vẹn, hoặc không thay đổi gì.
"""
import json
import math
import random
import re
import unicodedata

from django.db import connection, transaction
from django.db.models import F, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from .models import Building, Campus, EnvironmentLog, Floor, GreenArea, ParkingArea, Room, Tree

ENV_LOG_WINDOW = 5            # số bản ghi giữ lại cho mỗi đối tượng
MIN_INTERVAL_SECONDS = 55     # tối thiểu giữa 2 lần sinh tự động (chu kỳ chuẩn: 60 giây)
TREE_RADIUS_M = 25            # bán kính tìm cây quanh phòng
GREEN_NEAR_M = 30             # phòng cách mảng xanh <= 30 m => "gần mảng xanh"
GREEN_TREE_BUFFER_M = 10      # cây nằm trong/cách mảng xanh <= 10 m được tính là cây của mảng đó
METRIC_SRID = 32648           # UTM 48N — mét, phù hợp TP.HCM
ADVISORY_LOCK_KEY = 7_310_001

# Hệ số cửa sổ lấy sáng theo loại phòng (ánh sáng trong nhà / ngoài trời)
ROOM_WINDOW_FACTOR = {"classroom": 0.012, "lab": 0.010, "office": 0.010, "wc": 0.004}


# ───────────────────────── 1. QUY LUẬT THEO GIỜ ─────────────────────────

def get_level_factor(level):
    """
    Hệ số suy giảm ảnh hưởng của cây xanh và bóng mát theo tầng cao (Vertical Lapse Rate):
    - Tầng 1: 1.0 (nhận 100% bóng mát và độ ẩm đất)
    - Tầng 2: 0.75 (ngang tầm tán cây)
    - Tầng 3: 0.40 (ngang ngọn cây)
    - Tầng 4: 0.15 (vượt ngọn cây)
    - Tầng 5+: 0.08 (cách xa ngọn cây mặt đất)
    """
    lvl = max(1, int(level or 1))
    if lvl == 1:
        return 1.0
    elif lvl == 2:
        return 0.75
    elif lvl == 3:
        return 0.40
    elif lvl == 4:
        return 0.15
    else:
        return 0.08


def outdoor_baseline(local_dt_or_hour):
    """
    Trả về (nhiệt độ °C, độ ẩm %, ánh sáng lux) NGOÀI TRỜI theo giờ trong ngày.
    Nhận datetime hoặc float hour (ví dụ 10.0 cho 10h00).
    - Nhiệt độ: hình sin, thấp nhất ~05h (25.5°C), cao nhất ~14h (34.5°C).
    - Độ ẩm: ngược chiều nhiệt độ (sáng sớm ẩm, trưa khô).
    - Ánh sáng: 0 ban đêm, đỉnh ~12h (~90.000 lux), 7h ≈ 12.000, 10h ≈ 72.000.
    """
    if isinstance(local_dt_or_hour, (int, float)):
        h = float(local_dt_or_hour)
    else:
        h = local_dt_or_hour.hour + local_dt_or_hour.minute / 60 + local_dt_or_hour.second / 3600
    temp = 30.0 + 4.5 * math.cos(2 * math.pi * (h - 14) / 24)
    humidity = 75.0 - (temp - 25.5) * 2.2
    if 6 <= h <= 18:
        light = 90000 * math.sin(math.pi * (h - 6) / 12) ** 1.5
    else:
        light = 0.0
    return temp, humidity, light


def _clamp(value, low, high):
    return max(low, min(high, value))


# ───────────────────────── 2. TƯƠNG QUAN KHÔNG GIAN (PostGIS) ─────────────────────────

def _spatial_features():
    """
    Dùng ST_DWithin (trên hệ mét EPSG:32648) để lấy đặc trưng không gian cho mọi đối tượng.
    Trả về dict: {"room": {id: (n_tree, near_green)}, "green_area": {id: n_tree}, "campus": {id: (n_tree, green_pct)}}
    """
    tree_t, room_t = Tree._meta.db_table, Room._meta.db_table
    green_t, campus_t = GreenArea._meta.db_table, Campus._meta.db_table
    srid = METRIC_SRID
    out = {"room": {}, "green_area": {}, "campus": {}}

    with connection.cursor() as cur:
        cur.execute(
            f"""
            SELECT r.room_id,
                   (SELECT COUNT(*) FROM {tree_t} t
                     WHERE ST_DWithin(ST_Transform(t.geom, {srid}), ST_Transform(r.geom, {srid}), %s)),
                   EXISTS (SELECT 1 FROM {green_t} g
                     WHERE ST_DWithin(ST_Transform(g.geom, {srid}), ST_Transform(r.geom, {srid}), %s)),
                   COALESCE(fl.level, 1)
            FROM {room_t} r
            LEFT JOIN {Floor._meta.db_table} fl ON r.floor_id = fl.floor_id
            """,
            [TREE_RADIUS_M, GREEN_NEAR_M],
        )
        for rid, n_tree, near, lvl in cur.fetchall():
            out["room"][rid] = (int(n_tree), bool(near), int(lvl or 1))

        cur.execute(
            f"""
            SELECT g.area_id,
                   (SELECT COUNT(*) FROM {tree_t} t
                     WHERE ST_DWithin(ST_Transform(t.geom, {srid}), ST_Transform(g.geom, {srid}), %s))
            FROM {green_t} g
            """,
            [GREEN_TREE_BUFFER_M],
        )
        for gid, n_tree in cur.fetchall():
            out["green_area"][gid] = int(n_tree)

        cur.execute(
            f"""
            SELECT c.campus_id,
                   (SELECT COUNT(*) FROM {tree_t} t WHERE t.campus_id = c.campus_id),
                   COALESCE((SELECT SUM(ST_Area(ST_Transform(g.geom, {srid}))) FROM {green_t} g
                              WHERE g.campus_id = c.campus_id), 0)
                   / NULLIF(ST_Area(ST_Transform(c.geom, {srid})), 0) * 100
            FROM {campus_t} c
            """
        )
        for cid, n_tree, green_pct in cur.fetchall():
            out["campus"][cid] = (int(n_tree), float(green_pct or 0))
    return out


# ───────────────────────── 3. SINH SỐ LIỆU CHO TỪNG ĐỐI TƯỢNG ─────────────────────────

def _room_reading(rng, base, n_tree, near_green, room_type, level=1):
    t_out, h_out, l_out = base
    lvl_fac = get_level_factor(level)
    solar_gain = max(0.0, 0.45 * (level - 1))  # tầng cao hấp thụ bức xạ nhiệt từ mái/nắng
    cooling = (min(3.0, 0.35 * n_tree) + (1.2 if near_green else 0.0)) * lvl_fac
    stability = 1 / (1 + 0.3 * n_tree * lvl_fac + (0.5 * lvl_fac if near_green else 0))
    g_temp = rng.gauss(0, 0.5 * stability + 0.1) if rng else 0.0
    g_hum = rng.gauss(0, 1.8 * stability + 0.3) if rng else 0.0
    r_light = rng.uniform(0.92, 1.08) if rng else 1.0
    temp = t_out + 0.8 + solar_gain - cooling + g_temp
    hum = h_out + (min(10.0, 1.5 * n_tree) + (3.0 if near_green else 0)) * lvl_fac - (solar_gain * 1.5) + g_hum
    shade = 1 - min(0.5, 0.06 * n_tree * lvl_fac)
    win_fac = ROOM_WINDOW_FACTOR.get(room_type, 0.01) * (1.0 + 0.10 * (level - 1))
    light = l_out * win_fac * shade * r_light
    return temp, hum, light


def _green_reading(rng, base, n_tree):
    t_out, h_out, l_out = base
    cooling = 0.8 + min(2.5, 0.25 * n_tree)
    stability = 1 / (1 + 0.3 * n_tree)
    g_temp = rng.gauss(0, 0.5 * stability + 0.1) if rng else 0.0
    g_hum = rng.gauss(0, 1.8 * stability + 0.3) if rng else 0.0
    r_light = rng.uniform(0.92, 1.08) if rng else 1.0
    temp = t_out - cooling + g_temp
    hum = h_out + 4.0 + min(8.0, 1.0 * n_tree) + g_hum
    light = l_out * (1 - min(0.4, 0.04 * n_tree)) * r_light
    return temp, hum, light


def _campus_reading(rng, base, n_tree, green_pct):
    t_out, h_out, l_out = base
    cooling = min(2.0, 0.03 * n_tree) + min(1.5, 0.04 * green_pct)
    temp = t_out - cooling + rng.gauss(0, 0.3)
    hum = h_out + min(6.0, 0.1 * green_pct) + rng.gauss(0, 1.0)
    light = l_out * rng.uniform(0.95, 1.05)
    return temp, hum, light


def _finalize(reading):
    t, h, l = reading
    return round(_clamp(t, 15, 45), 1), round(_clamp(h, 20, 99), 1), round(max(0.0, l), 0)


# ───────────────────────── 4. CỬA SỔ TRƯỢT ─────────────────────────

def trim_sliding_window(keep=ENV_LOG_WINDOW):
    """
    Với MỖI đối tượng, giữ `keep` bản ghi mới nhất, xóa phần còn lại.
    Dùng ROW_NUMBER() PARTITION BY (room, green_area, campus) nên bản ghi thứ 6 mới
    đẩy bản ghi cũ nhất ra ngoài; không đụng chạm đối tượng khác.
    """
    ranked = EnvironmentLog.objects.annotate(
        rn=Window(
            expression=RowNumber(),
            partition_by=[F("room_id"), F("green_area_id"), F("campus_id")],
            order_by=[F("recorded_at").desc(), F("id").desc()],
        )
    )
    stale_ids = list(ranked.filter(rn__gt=keep).values_list("id", flat=True))
    if stale_ids:
        EnvironmentLog.objects.filter(id__in=stale_ids).delete()
    return len(stale_ids)


# ───────────────────────── 5. ĐIỂM VÀO CHÍNH ─────────────────────────

def run_tick(force=False, now=None):
    """
    Sinh 1 bản ghi mới cho mọi Room / GreenArea / Campus rồi dọn cửa sổ trượt.
    Trả về dict {"created": n, "deleted": m, "skipped": bool, "recorded_at": iso}.
    """
    now = now or timezone.now()
    with transaction.atomic():
        with connection.cursor() as cur:
            # Khóa theo transaction: các request đồng thời xếp hàng, không sinh trùng.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", [ADVISORY_LOCK_KEY])

        latest = EnvironmentLog.objects.order_by("-recorded_at").values_list("recorded_at", flat=True).first()
        if not force and latest and (now - latest).total_seconds() < MIN_INTERVAL_SECONDS:
            return {"created": 0, "deleted": 0, "skipped": True, "recorded_at": latest.isoformat()}

        rng = random.Random()
        base = outdoor_baseline(timezone.localtime(now))
        feats = _spatial_features()

        logs = []
        for room_id, room_type in Room.objects.values_list("room_id", "room_type"):
            n_tree, near, lvl = feats["room"].get(room_id, (0, False, 1))
            t, h, l = _finalize(_room_reading(rng, base, n_tree, near, room_type, level=lvl))
            logs.append(EnvironmentLog(room_id=room_id, temperature=t, humidity=h, light_intensity=l, recorded_at=now))
        for area_id in GreenArea.objects.values_list("area_id", flat=True):
            n_tree = feats["green_area"].get(area_id, 0)
            t, h, l = _finalize(_green_reading(rng, base, n_tree))
            logs.append(EnvironmentLog(green_area_id=area_id, temperature=t, humidity=h, light_intensity=l, recorded_at=now))
        for campus_id in Campus.objects.values_list("campus_id", flat=True):
            n_tree, green_pct = feats["campus"].get(campus_id, (0, 0.0))
            t, h, l = _finalize(_campus_reading(rng, base, n_tree, green_pct))
            logs.append(EnvironmentLog(campus_id=campus_id, temperature=t, humidity=h, light_intensity=l, recorded_at=now))

        EnvironmentLog.objects.bulk_create(logs)
        deleted = trim_sliding_window()
    return {"created": len(logs), "deleted": deleted, "skipped": False, "recorded_at": now.isoformat()}


# ───────────────────────── 6. ĐỌC DỮ LIỆU CHO API ─────────────────────────

TARGET_FIELD = {"room": "room_id", "green_area": "green_area_id", "campus": "campus_id"}


def serialize_log(log):
    return {
        "temperature": log.temperature,
        "humidity": log.humidity,
        "light_intensity": log.light_intensity,
        "recorded_at": timezone.localtime(log.recorded_at).isoformat(),
        "time_label": timezone.localtime(log.recorded_at).strftime("%H:%M:%S"),
    }


def get_environment(kind, pk):
    """Luôn trả về dict hợp lệ — không bao giờ null. Kèm phân tích không gian và đánh giá thông minh."""
    field = TARGET_FIELD[kind]
    history = list(EnvironmentLog.objects.filter(**{field: pk}).order_by("-recorded_at", "-id")[:ENV_LOG_WINDOW])
    spatial = get_spatial_density(kind, pk)
    if not history:
        return {
            "available": False,
            "message": "Chưa có dữ liệu cảm biến cho đối tượng này (hệ thống sẽ cập nhật sau tối đa 1 phút).",
            "latest": None,
            "history": [],
            "spatial": spatial,
            "evaluation": None,
        }
    latest_serialized = serialize_log(history[0])
    evaluation = evaluate_smart_comfort(kind, latest_serialized, spatial)
    return {
        "available": True,
        "message": "",
        "latest": latest_serialized,
        "history": [serialize_log(x) for x in history],
        "spatial": spatial,
        "evaluation": evaluation,
    }


# ───────────────────────── 7. CỤM 2: PHÂN TÍCH KHÔNG GIAN & ĐÁNH GIÁ THÔNG MINH ─────────────────────────

def get_spatial_density(kind, pk):
    """
    Tính mật độ phủ xanh cục bộ qua PostGIS (vùng đệm Buffer 25m quanh phòng hoặc 10m quanh mảng xanh).
    Phân loại mức độ che phủ: Cao / Trung bình / Thấp.
    """
    srid = METRIC_SRID
    tree_t = Tree._meta.db_table
    green_t = GreenArea._meta.db_table
    room_t = Room._meta.db_table
    campus_t = Campus._meta.db_table

    if kind == "room":
        with connection.cursor() as cur:
            cur.execute(
                f"""
                SELECT 
                    (SELECT COUNT(*) FROM {tree_t} t 
                      WHERE ST_DWithin(ST_Transform(t.geom, {srid}), ST_Transform(r.geom, {srid}), %s)),
                    EXISTS (SELECT 1 FROM {green_t} g 
                      WHERE ST_DWithin(ST_Transform(g.geom, {srid}), ST_Transform(r.geom, {srid}), %s)),
                    COALESCE(fl.level, 1)
                FROM {room_t} r
                LEFT JOIN {Floor._meta.db_table} fl ON r.floor_id = fl.floor_id
                WHERE r.room_id = %s
                """,
                [TREE_RADIUS_M, GREEN_NEAR_M, pk],
            )
            row = cur.fetchone()
            if not row:
                return {"tree_count": 0, "near_green": False, "level": 1, "tier": "Thấp", "tier_label": "Ít bóng cây"}
            tree_count, near_green, level = int(row[0] or 0), bool(row[1]), int(row[2] or 1)
            lvl_fac = get_level_factor(level)
            eff_trees = round(tree_count * lvl_fac, 1)

            if level >= 4:
                tier = "Thấp"
                tier_label = f"Tầng {level} (Cách xa ngọn cây - Bóng mát hạn chế)"
            elif tree_count >= 5 or (tree_count >= 3 and near_green):
                tier = "Cao" if level <= 2 else "Trung bình"
                tier_label = f"Tầng {level} (Mật độ phủ xanh {tier.lower()})"
            elif tree_count >= 2:
                tier = "Trung bình" if level <= 2 else "Thấp"
                tier_label = f"Tầng {level} (Che phủ vừa phải)"
            else:
                tier = "Thấp"
                tier_label = f"Tầng {level} (Ít bóng cây)"

            return {
                "tree_count": tree_count,
                "effective_tree_count": eff_trees,
                "level": level,
                "buffer_radius_m": TREE_RADIUS_M,
                "near_green": near_green,
                "tier": tier,
                "tier_label": tier_label,
            }

    elif kind == "green_area":
        with connection.cursor() as cur:
            cur.execute(
                f"""
                SELECT 
                    (SELECT COUNT(*) FROM {tree_t} t 
                      WHERE ST_DWithin(ST_Transform(t.geom, {srid}), ST_Transform(g.geom, {srid}), %s)),
                    ROUND(ST_Area(ST_Transform(g.geom, {srid}))::numeric, 1)
                FROM {green_t} g
                WHERE g.area_id = %s
                """,
                [GREEN_TREE_BUFFER_M, pk],
            )
            row = cur.fetchone()
            if not row:
                return {"tree_count": 0, "area_sqm": 0, "tier": "Thấp", "tier_label": "Thảm cỏ trống"}
            tree_count = int(row[0] or 0)
            area_sqm = float(row[1] or 0)
            if tree_count >= 4:
                tier, tier_label = "Cao", "Tán cây bao phủ dày"
            elif tree_count >= 1:
                tier, tier_label = "Trung bình", "Bóng mát đan xen"
            else:
                tier, tier_label = "Thấp", "Khu vực trống / Nắng trực tiếp"
            return {
                "tree_count": tree_count,
                "area_sqm": area_sqm,
                "tier": tier,
                "tier_label": tier_label,
            }

    elif kind == "campus":
        with connection.cursor() as cur:
            cur.execute(
                f"""
                SELECT 
                    (SELECT COUNT(*) FROM {tree_t} t WHERE t.campus_id = c.campus_id),
                    COALESCE((SELECT SUM(ST_Area(ST_Transform(g.geom, {srid}))) FROM {green_t} g WHERE g.campus_id = c.campus_id), 0)
                    / NULLIF(ST_Area(ST_Transform(c.geom, {srid})), 0) * 100
                FROM {campus_t} c
                WHERE c.campus_id = %s
                """,
                [pk],
            )
            row = cur.fetchone()
            tree_count = int(row[0] or 0) if row else 0
            green_pct = float(row[1] or 0) if row else 0.0
            return {
                "tree_count": tree_count,
                "green_pct": round(green_pct, 1),
                "tier": "Cao" if green_pct >= 20 else ("Trung bình" if green_pct >= 10 else "Thấp"),
                "tier_label": f"Độ phủ xanh toàn cơ sở: {round(green_pct, 1)}%",
            }
    return {}


def evaluate_smart_comfort(kind, latest_log, spatial):
    """
    Mô hình đánh giá thông minh (Rule-based / Weighted Multi-Criteria Scoring):
    - Phòng học: Điểm tiện nghi (Comfort Score 0-100) kết hợp Nhiệt độ (40%), Độ ẩm (30%),
      Ánh sáng (15%) và Mật độ cây xanh vùng đệm (15%). Gán nhãn và đề xuất hành động.
    - Mảng xanh: Cảnh báo nguy cơ khô hạn / stress nhiệt kết hợp Nhiệt độ, Độ ẩm, Cường độ nắng.
    """
    if not latest_log:
        return None

    temp = float(latest_log.get("temperature", 30))
    hum = float(latest_log.get("humidity", 60))
    lux = float(latest_log.get("light_intensity", 500))
    spatial = spatial or {}

    if kind == "room":
        # 1. Điểm nhiệt độ S_T (Chuẩn lý tưởng: 22 - 27°C)
        if 22.0 <= temp <= 27.0:
            s_t = 100.0
        elif temp < 22.0:
            s_t = max(40.0, 100.0 - (22.0 - temp) * 10.0)
        elif 27.0 < temp <= 30.0:
            s_t = 100.0 - (temp - 27.0) * 8.0
        elif 30.0 < temp <= 34.0:
            s_t = 76.0 - (temp - 30.0) * 12.0
        else:
            s_t = max(15.0, 28.0 - (temp - 34.0) * 10.0)

        # 2. Điểm độ ẩm S_H (Chuẩn lý tưởng: 45 - 65%)
        if 45.0 <= hum <= 65.0:
            s_h = 100.0
        elif hum < 45.0:
            s_h = max(35.0, 100.0 - (45.0 - hum) * 3.0)
        else:
            s_h = max(35.0, 100.0 - (hum - 65.0) * 2.5)

        # 3. Điểm ánh sáng S_L (Chuẩn chiếu sáng phòng học TCVN: 350 - 800 Lux)
        if 350.0 <= lux <= 850.0:
            s_l = 100.0
        elif lux < 350.0:
            s_l = max(30.0, 100.0 - ((350.0 - lux) / 350.0) * 60.0)
        else:
            s_l = max(40.0, 100.0 - min(60.0, ((lux - 850.0) / 1000.0) * 40.0))

        # 4. Điểm phủ xanh S_G
        tier = spatial.get("tier", "Thấp")
        s_g = 100.0 if tier == "Cao" else (75.0 if tier == "Trung bình" else 45.0)
        if spatial.get("near_green"):
            s_g = min(100.0, s_g + 10.0)

        comfort_score = round(0.40 * s_t + 0.30 * s_h + 0.15 * s_l + 0.15 * s_g)

        # Decision Tree phân loại
        if comfort_score >= 82:
            badge = "🌟 Thoáng mát lý tưởng"
            status_level = "good"
            color = "#15803d"
            advice = "Vi khí hậu phòng rất mát mẻ nhờ cây xanh bao phủ tốt và ánh sáng tự nhiên vừa phải. Lý tưởng cho việc học tập."
        elif comfort_score >= 70:
            badge = "🌤️ Tiện nghi ổn định"
            status_level = "normal"
            color = "#0284c7"
            advice = "Các thông số môi trường ở mức chuẩn, không khí ổn định."
        elif temp >= 31.0:
            badge = "🔥 Oi bức — Cần điều hòa"
            status_level = "warning"
            color = "#ea580c"
            advice = f"Nhiệt độ phòng đang khá cao ({temp}°C). Khuyến nghị bật điều hòa hoặc quạt thông gió."
        elif lux < 250:
            badge = "💡 Thiếu sáng tự nhiên"
            status_level = "warning"
            color = "#d97706"
            advice = f"Ánh sáng tự nhiên thấp ({int(lux)} Lux). Cần bật thêm đèn học để bảo vệ thị lực."
        else:
            badge = "⚠️ Kém thông thoáng"
            status_level = "warning"
            color = "#e11d48"
            advice = "Độ ẩm hoặc nhiệt độ chưa tối ưu, nên mở cửa sổ đón gió."

        return {
            "score": comfort_score,
            "badge": badge,
            "status_level": status_level,
            "color": color,
            "advice": advice,
            "sub_scores": {
                "temperature": round(s_t, 1),
                "humidity": round(s_h, 1),
                "light": round(s_l, 1),
                "green": round(s_g, 1),
            },
        }

    elif kind == "green_area":
        # Phát hiện khô hạn / stress nhiệt cho Mảng xanh
        if temp >= 33.5 and hum <= 52.0 and lux >= 35000:
            badge = "🚨 Nguy cơ khô hạn — Cần tưới"
            status_level = "alert"
            color = "#dc2626"
            advice = "Nắng gắt và độ ẩm thấp làm tăng tốc độ thoát hơi nước của cây. Đề xuất nhân viên tưới nước bổ sung vào chiều mát (sau 16h30) hoặc sáng sớm mai."
        elif temp >= 31.0 and hum <= 58.0:
            badge = "⚠️ Cần theo dõi tưới nước"
            status_level = "warning"
            color = "#d97706"
            advice = "Thời tiết khá khô nóng. Cần kiểm tra độ ẩm mặt đất định kỳ, đặc biệt là các thảm cỏ non và hoa cảnh."
        else:
            badge = "🌱 Sinh trưởng tốt — Đạt chuẩn"
            status_level = "good"
            color = "#15803d"
            advice = "Vi khí hậu mát mẻ và độ ẩm ổn định, rất thuận lợi cho cây cỏ quang hợp và phát triển."

        return {
            "score": None,
            "badge": badge,
            "status_level": status_level,
            "color": color,
            "advice": advice,
            "is_stressed": status_level in ("alert", "warning"),
        }

    return None


def get_all_rooms_spatial(campus_id=None):
    """
    Truy vấn hàng loạt (1 câu SQL PostGIS duy nhất) lấy mật độ cây xanh vùng đệm,
    trạng thái gần mảng xanh và cấp độ tầng cho toàn bộ phòng.
    """
    srid = METRIC_SRID
    tree_t = Tree._meta.db_table
    green_t = GreenArea._meta.db_table
    room_t = Room._meta.db_table
    floor_t = Floor._meta.db_table
    bld_t = Building._meta.db_table

    out = {}
    with connection.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                r.room_id,
                (SELECT COUNT(*) FROM {tree_t} t
                  WHERE t.geom IS NOT NULL AND r.geom IS NOT NULL
                    AND ST_DWithin(ST_Transform(t.geom, {srid}), ST_Transform(r.geom, {srid}), %s)),
                EXISTS (SELECT 1 FROM {green_t} g
                  WHERE g.geom IS NOT NULL AND r.geom IS NOT NULL
                    AND ST_DWithin(ST_Transform(g.geom, {srid}), ST_Transform(r.geom, {srid}), %s)),
                COALESCE(fl.level, 1)
            FROM {room_t} r
            LEFT JOIN {floor_t} fl ON r.floor_id = fl.floor_id
            LEFT JOIN {bld_t} b ON fl.building_id = b.building_id
            WHERE (%s IS NULL OR b.campus_id = %s)
            """,
            [TREE_RADIUS_M, GREEN_NEAR_M, campus_id, campus_id],
        )
        for rid, raw_trees, raw_near, raw_lvl in cur.fetchall():
            tree_count = int(raw_trees or 0)
            near_green = bool(raw_near)
            level = int(raw_lvl or 1)
            lvl_fac = get_level_factor(level)
            eff_trees = round(tree_count * lvl_fac, 1)

            if level >= 4:
                tier = "Thấp"
                tier_label = f"Tầng {level} (Cách xa ngọn cây - Bóng mát hạn chế)"
            elif tree_count >= 5 or (tree_count >= 3 and near_green):
                tier = "Cao" if level <= 2 else "Trung bình"
                tier_label = f"Tầng {level} (Mật độ phủ xanh {tier.lower()})"
            elif tree_count >= 2:
                tier = "Trung bình" if level <= 2 else "Thấp"
                tier_label = f"Tầng {level} (Che phủ vừa phải)"
            else:
                tier = "Thấp"
                tier_label = f"Tầng {level} (Ít bóng cây)"

            out[int(rid)] = {
                "tree_count": tree_count,
                "effective_tree_count": eff_trees,
                "level": level,
                "buffer_radius_m": TREE_RADIUS_M,
                "near_green": near_green,
                "tier": tier,
                "tier_label": tier_label,
            }
    return out


def predict_room_environment(room, target_hour=10.0, spatial=None):
    """
    Dự báo vi khí hậu và đánh giá thông minh cho 1 phòng học tại khung giờ cụ thể (ví dụ: 10h00 sáng).
    Kết hợp đường cong nhiệt bức xạ mặt trời giờ thực và độ che phủ tầng cao.
    """
    base = outdoor_baseline(target_hour)
    level = room.floor.level if (room.floor and room.floor.level) else 1
    if spatial is None:
        spatial = get_spatial_density("room", room.pk)
    n_tree = int(spatial.get("tree_count", 0))
    near_green = bool(spatial.get("near_green", False))

    reading = _room_reading(None, base, n_tree, near_green, room.room_type, level=level)
    t, h, l = _finalize(reading)
    hh = int(target_hour) % 24
    minute = int(round((target_hour % 1) * 60))
    if minute == 60:
        hh = (hh + 1) % 24
        minute = 0
    time_label = f"{hh:02d}:{minute:02d}"
    log_dict = {
        "temperature": t,
        "humidity": h,
        "light_intensity": l,
        "time_label": time_label,
    }
    evaluation = evaluate_smart_comfort("room", log_dict, spatial)
    return {
        "target_hour": target_hour,
        "time_label": time_label,
        "temperature": t,
        "humidity": h,
        "light_intensity": l,
        "spatial": spatial,
        "evaluation": evaluation,
    }


def predict_green_environment(green_area, target_hour=12.5, spatial=None):
    """
    Dự báo vi khí hậu & nguy cơ khô hạn cho Mảng xanh tại khung giờ cụ thể (ví dụ 12h30 trưa hoặc 14h00 chiều).
    """
    base = outdoor_baseline(target_hour)
    if spatial is None:
        spatial = get_spatial_density("green_area", green_area.pk)
    n_tree = int(spatial.get("tree_count", 0))
    reading = _green_reading(None, base, n_tree)
    t, h, l = _finalize(reading)
    hh = int(target_hour) % 24
    minute = int(round((target_hour % 1) * 60))
    if minute == 60:
        hh = (hh + 1) % 24
        minute = 0
    time_label = f"{hh:02d}:{minute:02d}"
    log_dict = {
        "temperature": t,
        "humidity": h,
        "light_intensity": l,
        "time_label": time_label,
    }
    evaluation = evaluate_smart_comfort("green_area", log_dict, spatial)
    return {
        "target_hour": target_hour,
        "time_label": time_label,
        "temperature": t,
        "humidity": h,
        "light_intensity": l,
        "spatial": spatial,
        "evaluation": evaluation,
    }


def _norm_str(text):
    if not text:
        return ""
    text = unicodedata.normalize('NFD', str(text))
    text = ''.join(c for c in text if unicodedata.category(c) != 'Mn')
    text = text.replace('đ', 'd').replace('Đ', 'd')
    return re.sub(r'\s+', ' ', text).strip().lower()


def find_landmark(q_norm, campus_id=None):
    """
    Nhận diện đối tượng mốc lân cận từ chuỗi tìm kiếm:
    - 'gần bãi đậu xe', 'gần bãi xe', 'gần xe học sinh', 'gần bãi xe hơi'...
    - 'gần căn tin', 'gần phòng thư viện', 'gần phòng a101', 'gần ctsv'...
    - 'gần tòa a', 'gần tòa b'...
    - 'gần bãi cỏ'...
    Hỗ trợ các từ chỉ vị trí tương đương: gần / sát / cạnh / quanh / xung quanh.
    """
    m = re.search(
        r'\b(?:g[aâà]n|s[aá]t(?:\s+c[aạ]nh)?|c[aạ]nh|xung\s+quanh|quanh)\s+(?:khu\s+v[uư][cợ]\s+|v[uư]ng\s+|ch[oỗ]\s+)?([a-z0-9_\.\s]+)',
        q_norm,
    )
    if not m:
        return None
    raw_target = m.group(1).strip()
    target = re.sub(
        r'\s+(?:trong\s+truong|co\s+so.*|o\s+.*|ban\s+kinh.*|duoi\s+\d+.*|cach\s+\d+.*|'
        r'buoi\s+(?:sang|trua|chieu|toi).*|(?:sang|trua|chieu|toi)(?:\s+nay|\s+mai)?$|'
        r'vao\s+.*|luc\s+.*|tam\s+\d+.*|thu\s+[2-7a-z]+.*|t[2-7]\b.*|chu\s+nhat.*|hom\s+nay.*|ngay\s+mai.*|'
        r'tiet\s+\d+.*|nhat$|thoang\s+mat.*|mat\s+me.*|ram\s+mat.*)$',
        '',
        raw_target,
    ).strip()
    target_norm = _norm_str(target)
    if not target_norm or target_norm in {'nhat', 'day', 'do', 'mang xanh', 'cay xanh', 'khong gian xanh', 'vung xanh'}:
        return None
    if target_norm.startswith('nhat '):
        return None

    # Chuẩn hóa từ đồng nghĩa thông dụng trong trường học
    target_norm = re.sub(r'\bcang\s+tin\b', 'can tin', target_norm)
    target_norm = re.sub(r'\bctsv\b', 'cong tac sinh vien', target_norm)
    target_norm = re.sub(r'\bnha\s+xe\b', 'bai xe', target_norm)

    # 1. Thử khớp bãi xe
    p_qs = ParkingArea.objects.filter(geom__isnull=False)
    if campus_id:
        p_qs = p_qs.filter(campus_id=campus_id)
    if any(k in target_norm for k in ['bai xe', 'bai dau xe', 'xe', 'dau xe', 'do xe', 'gui xe']):
        best_p = None
        target_tokens = [w for w in target_norm.split() if w not in ['bai', 'xe', 'dau', 'do', 'gui', 'gan', 'sat', 'canh', 'quanh']]
        if target_tokens:
            for p in p_qs:
                p_norm = _norm_str(p.name)
                if any(w in p_norm for w in target_tokens):
                    best_p = p
                    break
        best_p = best_p or p_qs.order_by('-capacity').first()
        if best_p:
            return {"name": best_p.name, "type": "parking", "geom_wkt": best_p.geom.wkt, "campus_id": best_p.campus_id}

    # 2. Thử khớp tòa nhà
    b_qs = Building.objects.filter(geom__isnull=False)
    if campus_id:
        b_qs = b_qs.filter(campus_id=campus_id)
    if 'toa' in target_norm.split():
        tokens = [w for w in target_norm.split() if w not in ['toa', 'gan', 'khu', 'nha', 'sat', 'canh', 'quanh']]
        for b in sorted(b_qs, key=lambda x: len(x.name), reverse=True):
            b_norm = _norm_str(b.name)
            if tokens and all(re.search(r'(?<!\w)' + re.escape(w) + r'(?!\w)', b_norm) for w in tokens):
                return {"name": b.name, "type": "building", "geom_wkt": b.geom.wkt, "campus_id": b.campus_id}
        for b in b_qs:
            b_norm = _norm_str(b.name)
            if any(re.search(r'(?<!\w)' + re.escape(w) + r'(?!\w)', b_norm) for w in tokens):
                return {"name": b.name, "type": "building", "geom_wkt": b.geom.wkt, "campus_id": b.campus_id}

    # 3. Thử khớp phòng / căn tin / thư viện / văn phòng
    r_qs = Room.objects.filter(geom__isnull=False).select_related("floor__building")
    if campus_id:
        r_qs = r_qs.filter(floor__building__campus_id=campus_id)
    tokens = [w for w in target_norm.split() if w not in ['phong', 'lop', 'gan', 'khu', 'sat', 'canh', 'quanh']]
    if tokens:
        # Ưu tiên tìm phòng khớp tất cả các từ trong tokens
        for r in r_qs:
            r_norm = _norm_str(r.name)
            if all(w in r_norm for w in tokens):
                return {"name": r.name, "type": "room", "geom_wkt": r.geom.wkt, "campus_id": r.floor.building.campus_id}
        # Nếu chỉ có 1 từ (ví dụ 'a101', 'a3.301'), cho phép khớp từ nguyên vẹn
        if len(tokens) == 1:
            for r in r_qs:
                r_norm = _norm_str(r.name)
                if any(re.search(r'(?<!\w)' + re.escape(w) + r'(?!\w)', r_norm) for w in tokens):
                    return {"name": r.name, "type": "room", "geom_wkt": r.geom.wkt, "campus_id": r.floor.building.campus_id}

    # 4. Thử khớp mảng xanh cụ thể (vd: 'gần bãi cỏ', 'gần vườn hoa hồng')
    g_qs = GreenArea.objects.filter(geom__isnull=False)
    if campus_id:
        g_qs = g_qs.filter(campus_id=campus_id)
    green_tokens = [w for w in target_norm.split() if w not in ['mang', 'xanh', 'gan', 'khu', 'sat', 'canh', 'quanh']]
    if green_tokens:
        for g in g_qs:
            g_norm = _norm_str(g.name)
            if any(w in g_norm for w in green_tokens):
                return {"name": g.name, "type": "green", "geom_wkt": g.geom.wkt, "campus_id": g.campus_id}

    return None


def find_shade_canopy_clusters(campus_id=None, radius_m=7.0, near_wkt=None, near_name="", user_proximity_dist=None):
    """
    Phân tích không gian cụm tán cây liên hoàn (Canopy Corridors & Clusters) qua PostGIS.
    Khi có mốc lân cận (near_wkt), hệ thống tự động lọc chính xác các cây ở cự ly gần mốc
    (thay vì gom tất cả cây toàn trường), tổng hợp đa giác bóng mát thực tế và đo cự ly chính xác.
    """
    srid = METRIC_SRID
    canopy_radius = max(3.0, min(12.0, float(radius_m or 6.5)))
    eps = canopy_radius * 2.2

    with connection.cursor() as cur:
        if near_wkt:
            # 1. Tìm khoảng cách từ cây gần nhất của cơ sở tới mốc
            cur.execute(f"""
                SELECT MIN(ST_Distance(ST_Transform(t.geom, {srid}), ST_Transform(ST_GeomFromText(%s, 4326), {srid})))
                FROM map_app_tree t
                WHERE t.geom IS NOT NULL AND (%s IS NULL OR t.campus_id = %s);
            """, [near_wkt, campus_id, campus_id])
            min_dist_row = cur.fetchone()
            min_dist = float(min_dist_row[0]) if min_dist_row and min_dist_row[0] is not None else 0.0

            if user_proximity_dist and float(user_proximity_dist) >= 8.0:
                max_proximity = max(float(user_proximity_dist), min_dist + 5.0)
            else:
                max_proximity = max(15.0, min_dist + 6.0)

            # 2. Gom cụm chỉ những cây nằm trong phạm vi lân cận mốc
            cur.execute(f"""
                WITH near_trees AS (
                    SELECT 
                        t.tree_id, t.species, t.campus_id, c.name AS campus_name,
                        ST_Transform(t.geom, {srid}) AS geom_m
                    FROM map_app_tree t
                    LEFT JOIN map_app_campus c ON t.campus_id = c.campus_id
                    WHERE t.geom IS NOT NULL 
                      AND (%s IS NULL OR t.campus_id = %s)
                      AND ST_Distance(ST_Transform(t.geom, {srid}), ST_Transform(ST_GeomFromText(%s, 4326), {srid})) <= %s
                ),
                clustered AS (
                    SELECT 
                        tree_id, species, campus_id, campus_name, geom_m,
                        ST_ClusterDBSCAN(geom_m, eps := %s, minpoints := 1) OVER (PARTITION BY campus_id) AS cid
                    FROM near_trees
                )
                SELECT 
                    cid,
                    campus_id,
                    MAX(campus_name) AS campus_name,
                    COUNT(*) AS tree_count,
                    string_agg(DISTINCT COALESCE(species, 'Cây bóng mát'), ', ') AS species_list,
                    ROUND(ST_Area(ST_Union(ST_Buffer(geom_m, %s)))::numeric, 1) AS shade_area_sqm,
                    ST_AsGeoJSON(ST_Transform(ST_Union(ST_Buffer(geom_m, %s)), 4326)) AS geojson,
                    ST_Y(ST_Transform(ST_Centroid(ST_Union(geom_m)), 4326)) AS lat,
                    ST_X(ST_Transform(ST_Centroid(ST_Union(geom_m)), 4326)) AS lng,
                    ROUND(ST_Distance(ST_Union(ST_Buffer(geom_m, %s)), ST_Transform(ST_GeomFromText(%s, 4326), {srid}))::numeric, 1) AS dist_m
                FROM clustered
                GROUP BY campus_id, cid
                ORDER BY dist_m ASC, tree_count DESC;
            """, [campus_id, campus_id, near_wkt, max_proximity, eps, canopy_radius, canopy_radius, canopy_radius, near_wkt])
        else:
            cur.execute(f"""
                WITH tree_pts AS (
                    SELECT 
                        t.tree_id, t.species, t.campus_id, c.name AS campus_name,
                        ST_Transform(t.geom, {srid}) AS geom_m,
                        ST_ClusterDBSCAN(ST_Transform(t.geom, {srid}), eps := %s, minpoints := 1) OVER (PARTITION BY t.campus_id) AS cid
                    FROM map_app_tree t
                    LEFT JOIN map_app_campus c ON t.campus_id = c.campus_id
                    WHERE t.geom IS NOT NULL AND (%s IS NULL OR t.campus_id = %s)
                )
                SELECT 
                    cid,
                    campus_id,
                    MAX(campus_name) AS campus_name,
                    COUNT(*) AS tree_count,
                    string_agg(DISTINCT COALESCE(species, 'Cây bóng mát'), ', ') AS species_list,
                    ROUND(ST_Area(ST_Union(ST_Buffer(geom_m, %s)))::numeric, 1) AS shade_area_sqm,
                    ST_AsGeoJSON(ST_Transform(ST_Union(ST_Buffer(geom_m, %s)), 4326)) AS geojson,
                    ST_Y(ST_Transform(ST_Centroid(ST_Union(geom_m)), 4326)) AS lat,
                    ST_X(ST_Transform(ST_Centroid(ST_Union(geom_m)), 4326)) AS lng,
                    0.0 AS dist_m
                FROM tree_pts
                GROUP BY campus_id, cid
                ORDER BY tree_count DESC, shade_area_sqm DESC;
            """, [eps, campus_id, campus_id, canopy_radius, canopy_radius])
        rows = cur.fetchall()

    clusters = []
    for r in rows:
        cid, camp_id, camp_name, tree_count, species_str, area_sqm, geojson_str, lat, lng, dist_m = r
        tree_count = int(tree_count or 0)
        area_sqm = float(area_sqm or 0)
        dist_m = float(dist_m or 0)
        gj = json.loads(geojson_str) if geojson_str else None

        if near_name:
            if dist_m <= 0.5:
                dist_str = f"Sát cạnh {near_name}"
            else:
                dist_str = f"Cách {near_name} {int(round(dist_m))}m"
            badge = f"🌳 {dist_str} ({tree_count} cây · {area_sqm} m²)"
            if tree_count >= 3:
                name = f"Hành lang bóng mát ({tree_count} cây - {dist_str})"
                desc = f"{dist_str} · Vùng bóng râm liền khối do {tree_count} cây ({species_str}) che phủ, tổng diện tích râm mát ước tính {area_sqm} m² (bán kính tán {int(canopy_radius)}m)."
            elif tree_count == 2:
                name = f"Cụm bóng mát đôi ({species_str} - {dist_str})"
                desc = f"{dist_str} · Bóng mát của 2 cây lân cận ({species_str}), diện tích râm mát {area_sqm} m²."
            else:
                name = f"Bóng mát {species_str} ({dist_str})"
                desc = f"{dist_str} · Tán cây bóng mát {species_str}, diện tích râm mát {area_sqm} m²."
        else:
            if tree_count >= 3:
                name = f"Hành lang bóng mát liên hoàn ({tree_count} cây)"
                desc = f"Vùng bóng râm liền khối do {tree_count} cây ({species_str}) che phủ, tổng diện tích râm mát ước tính {area_sqm} m² (bán kính tán {int(canopy_radius)}m)."
                badge = f"🌳 Tán phủ dày ({tree_count} cây · {area_sqm} m²)"
            elif tree_count == 2:
                name = f"Cụm bóng mát đôi ({species_str})"
                desc = f"Bóng mát đan xen của 2 cây lân cận ({species_str}), diện tích che phủ {area_sqm} m² (bán kính tán {int(canopy_radius)}m)."
                badge = f"🌳 Tán đôi ({area_sqm} m²)"
            else:
                name = f"Bóng mát {species_str}"
                desc = f"Tán cây đơn lẻ bán kính {int(canopy_radius)}m, diện tích râm mát {area_sqm} m²."
                badge = f"🌳 Tán đơn ({area_sqm} m²)"

        clusters.append({
            "id": f"cluster_{camp_id}_{cid}",
            "cluster_id": cid,
            "campus_pk": camp_id,
            "campus": camp_name or "",
            "tree_count": tree_count,
            "species_list": species_str,
            "area_sqm": area_sqm,
            "search_radius_m": canopy_radius,
            "canopy_radius_m": canopy_radius,
            "distance_m": dist_m,
            "near_name": near_name,
            "name": name,
            "description": desc,
            "badge": badge,
            "dist_m": dist_m,
            "lat": float(lat) if lat else 0.0,
            "lng": float(lng) if lng else 0.0,
            "geojson": gj,
        })
    return clusters


def analyze_green_canopy_density(campus_id=None):
    """
    Phân tích mật độ che phủ mảng xanh khoa học qua PostGIS:
    - Tính diện tích m² thực tế (UTM 48N - EPSG:32648).
    - Tính số lượng cây bóng mát che chở vùng đệm (12m).
    - Phân cấp 3 mức: Cao / Trung bình / Thấp kèm khuyến nghị giải pháp quy hoạch sinh thái.
    """
    srid = METRIC_SRID
    with connection.cursor() as cur:
        cur.execute(f"""
            SELECT 
                g.area_id, g.name, g.type, g.campus_id, c.name AS campus_name,
                ROUND(ST_Area(ST_Transform(g.geom, {srid}))::numeric, 1) as area_sqm,
                (SELECT COUNT(*) FROM map_app_tree t 
                 WHERE t.campus_id = g.campus_id 
                   AND ST_DWithin(ST_Transform(t.geom, {srid}), ST_Transform(g.geom, {srid}), 12.0)) as tree_count,
                ST_AsGeoJSON(g.geom) as geojson,
                ST_Y(ST_Centroid(g.geom)) as lat,
                ST_X(ST_Centroid(g.geom)) as lng
            FROM map_app_greenarea g
            LEFT JOIN map_app_campus c ON g.campus_id = c.campus_id
            WHERE (%s IS NULL OR g.campus_id = %s)
            ORDER BY g.campus_id, tree_count DESC, area_sqm DESC;
        """, [campus_id, campus_id])
        rows = cur.fetchall()

    results = []
    for r in rows:
        gid, name, gtype, camp_id, camp_name, area_sqm, tree_count, gj_str, lat, lng = r
        tree_count = int(tree_count or 0)
        area_sqm = float(area_sqm or 0)
        gj = json.loads(gj_str) if gj_str else None

        if tree_count >= 4:
            tier = "Cao"
            tier_label = f"Tán cây bao phủ dày ({tree_count} cây bóng mát)"
            badge = "🌿 Mật độ phủ xanh CAO"
            color = "#15803d"
            advice = "Tán cây tầng cao kết hợp thảm thực vật tạo vi khí hậu mát mẻ, che chắn bức xạ mặt trời tốt. Duy trì chăm sóc và cắt tỉa định kỳ."
        elif tree_count >= 1:
            tier = "Trung bình"
            tier_label = f"Bóng mát đan xen ({tree_count} cây bóng mát)"
            badge = "🌤️ Mật độ phủ xanh TRUNG BÌNH"
            color = "#0284c7"
            advice = "Có bóng mát rải rác nhưng vẫn còn khoảng nắng. Đề xuất trồng thêm 2-3 cây bóng mát thân gỗ tán rộng."
        else:
            tier = "Thấp"
            tier_label = "Bề mặt trống / Thiếu bóng mát tầng cao"
            badge = "⚠️ Mật độ phủ xanh THẤP"
            color = "#ea580c"
            advice = "Khu vực hấp thụ nhiệt cao do thiếu tán cây che phủ. Đề xuất quy hoạch trồng cây bóng mát (Sao đen, Bàng Đài Loan, Giáng hương) để giảm nhiệt khuôn viên."

        results.append({
            "id": gid,
            "name": name,
            "type": gtype,
            "campus_pk": camp_id,
            "campus": camp_name or "",
            "area_sqm": area_sqm,
            "tree_count": tree_count,
            "tier": tier,
            "tier_label": tier_label,
            "badge": badge,
            "color": color,
            "advice": advice,
            "lat": float(lat) if lat else 0.0,
            "lng": float(lng) if lng else 0.0,
            "geojson": gj,
        })
    return results


def find_shade_zones(campus_id=None, radius_m=5.0):
    """Tương thích ngược — chuyển tiếp tới hàm phân tích cụm tán cây find_shade_canopy_clusters."""
    return find_shade_canopy_clusters(campus_id=campus_id, radius_m=radius_m)


# ═════════════════════════════════════════════════════════════════
# PHÂN TÍCH KHU VỰC THIẾU CÂY XANH / CẦN BỔ SUNG BÓNG MÁT
# ═════════════════════════════════════════════════════════════════
DEFICIT_TREE_CANOPY_R = 5.0      # bán kính tán cây hiện hữu (m) dùng để trừ vùng đã có bóng
NEW_TREE_CANOPY_SQM = 28.0       # diện tích bóng của 1 cây trồng mới (m²) — chuẩn 25–35 m²
PARKING_TARGET_COVER = 0.65      # mục tiêu tỉ lệ bóng mát cho bãi xe
OPEN_GROUND_TARGET_COVER = 0.40  # mục tiêu cho sân/khoảng trống ngoài trời
OPEN_GROUND_MIN_SQM = 80.0       # bỏ qua mảnh đất trống nhỏ hơn ngưỡng này
OPEN_GROUND_MAX_ZONES = 6        # tối đa số vùng sân trống trả về cho mỗi cơ sở
OPEN_GROUND_USE_BUFFER_M = 20    # chỉ xét sân trống trong phạm vi 20 m quanh tòa nhà/bãi xe (khu vực có người sử dụng)
DEFICIT_SPECIES = "Bàng Đài Loan, Giáng hương, Lim xẹt, Sao đen"
_PRIORITY_RANK = {"Khẩn cấp": 0, "Cần thiết": 1, "Theo dõi": 2}
_PRIORITY_COLOR = {"Khẩn cấp": "#dc2626", "Cần thiết": "#f97316", "Theo dõi": "#eab308"}


def _sun_exposure(target_hour=None, now=None):
    """
    Ước lượng bức xạ & nhiệt độ bề mặt phơi nắng theo giờ (dùng chung mô hình outdoor_baseline
    của IoT Simulator). Ngoài khung 8h–17h thì đánh giá ở 13h (giờ nắng cao điểm) để
    kết quả vẫn có ý nghĩa quy hoạch.
    Trả về dict: hour, hour_label, air_temp, lux, surface_temp, shade_temp, note.
    """
    if target_hour is None:
        now = now or timezone.localtime(timezone.now())
        hour = now.hour + now.minute / 60.0
    else:
        hour = float(target_hour)
    note = ""
    if hour < 8.0 or hour > 17.0:
        note = " (ngoài giờ nắng — đánh giá ở giờ cao điểm 13:00)"
        hour = 13.0
    air, _hum, lux = outdoor_baseline(hour)
    sun_ratio = _clamp(lux / 90000.0, 0.0, 1.0)
    surface = air + 7.5 * sun_ratio          # bề mặt bê tông/nhựa không bóng râm
    shaded = air - 1.0 * sun_ratio           # bề mặt dưới tán cây
    hh = int(hour)
    mm = int(round((hour - hh) * 60))
    if mm == 60:
        hh, mm = hh + 1, 0
    return {
        "hour": hour,
        "hour_label": f"{hh:02d}:{mm:02d}",
        "air_temp": round(air, 1),
        "lux": int(lux),
        "surface_temp": round(surface, 1),
        "shade_temp": round(shaded, 1),
        "note": note,
    }


def _deficit_priority_parking(deficit_ratio, surface_temp):
    pct = deficit_ratio * 100.0
    if pct >= 60.0 or (pct >= 50.0 and surface_temp >= 40.0):
        return "Khẩn cấp"
    if pct >= 35.0:
        return "Cần thiết"
    if pct >= 15.0:
        return "Theo dõi"
    return None


def _deficit_priority_open(area_sqm, surface_temp):
    if area_sqm >= 250.0 and surface_temp >= 38.0:
        return "Khẩn cấp"
    if area_sqm >= 120.0:
        return "Cần thiết"
    return "Theo dõi"


def analyze_tree_deficit_zones(campus_id=None, target_hour=None, now=None):
    """
    Phân tích KHU VỰC THIẾU CÂY XANH / CẦN BỔ SUNG BÓNG MÁT bằng PostGIS:
      1. Bãi xe: diện tích hở nắng = ST_Difference(bãi xe, ST_Union(ST_Buffer(cây, 5m))).
      2. Sân/khoảng trống ngoài trời: Khuôn viên − Tòa nhà − Bãi xe − Mảng xanh − Tán cây,
         lọc nhiễu bằng ST_Buffer âm/dương, tách mảnh bằng ST_Dump.
      3. Kết hợp mô hình nắng–nhiệt (outdoor_baseline) để xếp mức ưu tiên và nhiệt độ bề mặt.
      4. Đề xuất số cây cần bổ sung = ceil(diện tích cần che / 28 m²).
    Mọi truy vấn lọc theo campus_id => không lẫn dữ liệu giữa các cơ sở.
    Trả về (zones: list[dict], meta: dict).
    """
    srid = METRIC_SRID
    r = DEFICIT_TREE_CANOPY_R
    sun = _sun_exposure(target_hour, now)
    zones = []

    with connection.cursor() as cur:
        # ── 1. BÃI XE ──
        cur.execute(f"""
            SELECT q.parking_id, q.name, q.campus_id, q.campus_name, q.capacity,
                   ST_Area(q.pm) AS total_sqm,
                   ST_Area(q.un) AS unshaded_sqm,
                   ST_AsGeoJSON(ST_Transform(q.un, 4326)) AS geojson,
                   ST_Y(ST_Transform(ST_Centroid(q.pm), 4326)) AS lat,
                   ST_X(ST_Transform(ST_Centroid(q.pm), 4326)) AS lng,
                   (SELECT COUNT(*) FROM map_app_tree t
                     WHERE t.geom IS NOT NULL AND t.campus_id = q.campus_id
                       AND ST_DWithin(ST_Transform(t.geom, {srid}), q.pm, {r})) AS tree_near
            FROM (
                SELECT p.parking_id, p.name, p.campus_id, c.name AS campus_name, p.capacity, m.pm,
                       ST_CollectionExtract(
                           ST_MakeValid(ST_Difference(m.pm, COALESCE(cn.canopy, ST_GeomFromText('POLYGON EMPTY', {srid})))),
                           3) AS un
                FROM map_app_parkingarea p
                LEFT JOIN map_app_campus c ON c.campus_id = p.campus_id
                CROSS JOIN LATERAL (SELECT ST_MakeValid(ST_Transform(p.geom, {srid})) AS pm) m
                LEFT JOIN LATERAL (
                    SELECT ST_Union(ST_Buffer(ST_Transform(t.geom, {srid}), {r})) AS canopy
                    FROM map_app_tree t
                    WHERE t.geom IS NOT NULL AND t.campus_id = p.campus_id
                      AND ST_DWithin(ST_Transform(t.geom, {srid}), m.pm, {r})
                ) cn ON TRUE
                WHERE p.geom IS NOT NULL AND (%s IS NULL OR p.campus_id = %s)
            ) q
            ORDER BY q.campus_id, q.parking_id;
        """, [campus_id, campus_id])
        parking_rows = cur.fetchall()

        # ── 2. SÂN / KHOẢNG TRỐNG NGOÀI TRỜI ──
        cur.execute(f"""
            WITH base AS (
                SELECT c.campus_id, c.name AS campus_name,
                       ST_MakeValid(ST_Transform(c.geom, {srid})) AS g
                FROM map_app_campus c
                WHERE c.geom IS NOT NULL AND (%s IS NULL OR c.campus_id = %s)
            ),
            occ AS (
                SELECT b.campus_id, b.campus_name, b.g,
                    COALESCE((SELECT ST_Union(ST_MakeValid(ST_Transform(x.geom, {srid})))
                              FROM map_app_building x WHERE x.campus_id = b.campus_id AND x.geom IS NOT NULL),
                             ST_GeomFromText('POLYGON EMPTY', {srid})) AS bld_u,
                    COALESCE((SELECT ST_Union(ST_MakeValid(ST_Transform(x.geom, {srid})))
                              FROM map_app_parkingarea x WHERE x.campus_id = b.campus_id AND x.geom IS NOT NULL),
                             ST_GeomFromText('POLYGON EMPTY', {srid})) AS park_u,
                    COALESCE((SELECT ST_Union(ST_MakeValid(ST_Transform(x.geom, {srid})))
                              FROM map_app_greenarea x WHERE x.campus_id = b.campus_id AND x.geom IS NOT NULL),
                             ST_GeomFromText('POLYGON EMPTY', {srid})) AS green_u,
                    COALESCE((SELECT ST_Union(ST_Buffer(ST_Transform(x.geom, {srid}), {r}))
                              FROM map_app_tree x WHERE x.campus_id = b.campus_id AND x.geom IS NOT NULL),
                             ST_GeomFromText('POLYGON EMPTY', {srid})) AS tree_u
                FROM base b
            ),
            opened AS (
                SELECT o.campus_id, o.campus_name,
                       ST_Buffer(ST_Buffer(
                           ST_Intersection(
                               ST_MakeValid(ST_Difference(o.g, ST_Union(ARRAY[o.bld_u, o.park_u, o.green_u, o.tree_u]))),
                               ST_Buffer(ST_Union(o.bld_u, o.park_u), {OPEN_GROUND_USE_BUFFER_M})
                           ), -1.5), 1.5) AS og
                FROM occ o
            )
            SELECT op.campus_id, op.campus_name,
                   ST_Area(d.geom) AS area_sqm,
                   ST_AsGeoJSON(ST_Transform(d.geom, 4326)) AS geojson,
                   ST_Y(ST_Transform(ST_Centroid(d.geom), 4326)) AS lat,
                   ST_X(ST_Transform(ST_Centroid(d.geom), 4326)) AS lng,
                   (SELECT x.name FROM map_app_building x
                     WHERE x.campus_id = op.campus_id AND x.geom IS NOT NULL
                     ORDER BY ST_Distance(ST_Transform(x.geom, {srid}), d.geom) LIMIT 1) AS near_building,
                   (SELECT ROUND(ST_Distance(ST_Transform(x.geom, {srid}), d.geom)::numeric, 0)
                      FROM map_app_building x
                     WHERE x.campus_id = op.campus_id AND x.geom IS NOT NULL
                     ORDER BY ST_Distance(ST_Transform(x.geom, {srid}), d.geom) LIMIT 1) AS near_dist
            FROM opened op
            CROSS JOIN LATERAL ST_Dump(op.og) d
            WHERE ST_GeometryType(d.geom) = 'ST_Polygon' AND ST_Area(d.geom) >= %s
            ORDER BY op.campus_id, ST_Area(d.geom) DESC;
        """, [campus_id, campus_id, OPEN_GROUND_MIN_SQM])
        open_rows = cur.fetchall()

    # ── Xử lý bãi xe ──
    for (pk, name, camp_id, camp_name, capacity, total, unshaded, gj_str, lat, lng, tree_near) in parking_rows:
        total = float(total or 0)
        unshaded = float(unshaded or 0)
        if total <= 0:
            continue
        ratio = min(1.0, unshaded / total)
        priority = _deficit_priority_parking(ratio, sun["surface_temp"])
        if not priority:
            continue
        shaded_sqm = max(0.0, total - unshaded)
        need_cover = max(0.0, PARKING_TARGET_COVER * total - shaded_sqm)
        trees_needed = max(1, int(math.ceil(need_cover / NEW_TREE_CANOPY_SQM)))
        pct = round(ratio * 100)
        gj = json.loads(gj_str) if gj_str and unshaded >= 1.0 else None
        desc = (
            f"Diện tích {round(total)} m², hở nắng {round(unshaded)} m² ({pct}%), "
            f"hiện có {int(tree_near or 0)} cây trong/sát bãi. "
            f"Nhiệt độ bề mặt ước tính {sun['surface_temp']}°C lúc {sun['hour_label']} "
            f"(cao hơn vùng có bóng cây ~{round(sun['surface_temp'] - sun['shade_temp'], 1)}°C)."
        )
        advice = (
            f"Khuyến nghị trồng bổ sung khoảng {trees_needed} cây thân gỗ tán rộng "
            f"({DEFICIT_SPECIES}) dọc phía Tây/Tây Nam để cản nắng chiều, "
            f"đạt độ che mát tối thiểu {int(PARKING_TARGET_COVER * 100)}%."
        )
        zones.append({
            "id": f"deficit_parking_{pk}", "kind": "parking", "kind_label": "Bãi xe",
            "ref_id": pk, "name": name, "campus_pk": camp_id, "campus": camp_name or "",
            "total_sqm": round(total, 1), "unshaded_sqm": round(unshaded, 1),
            "deficit_pct": pct, "shaded_pct": 100 - pct,
            "trees_near": int(tree_near or 0), "trees_needed": trees_needed,
            "priority": priority, "color": _PRIORITY_COLOR[priority],
            "surface_temp": sun["surface_temp"], "hour_label": sun["hour_label"],
            "description": desc, "advice": advice,
            "lat": float(lat) if lat else 0.0, "lng": float(lng) if lng else 0.0,
            "geojson": gj, "capacity": capacity,
        })

    # ── Xử lý sân / khoảng trống (giới hạn số vùng mỗi cơ sở) ──
    per_campus = {}
    for (camp_id, camp_name, area, gj_str, lat, lng, near_b, near_d) in open_rows:
        cnt = per_campus.get(camp_id, 0)
        if cnt >= OPEN_GROUND_MAX_ZONES:
            continue
        per_campus[camp_id] = cnt + 1
        area = float(area or 0)
        priority = _deficit_priority_open(area, sun["surface_temp"])
        trees_needed = max(1, int(math.ceil(OPEN_GROUND_TARGET_COVER * area / NEW_TREE_CANOPY_SQM)))
        loc = ""
        if near_b:
            nd = int(near_d or 0)
            loc = f"gần {near_b}" if nd <= 2 else f"cách {near_b} {nd}m"
        name = f"Sân trống thiếu bóng mát ({loc})" if loc else "Sân trống thiếu bóng mát"
        desc = (
            f"Khoảng trống ngoài trời {round(area)} m² không có tán cây, mái che hay công trình che nắng"
            f"{' · ' + loc if loc else ''}. Nhiệt độ bề mặt ước tính {sun['surface_temp']}°C lúc {sun['hour_label']}."
        )
        advice = (
            f"Khuyến nghị trồng khoảng {trees_needed} cây bóng mát ({DEFICIT_SPECIES}) hoặc lắp giàn/mái che "
            f"dọc lối đi để giảm hấp thụ nhiệt."
        )
        zones.append({
            "id": f"deficit_open_{camp_id}_{per_campus[camp_id]}", "kind": "open", "kind_label": "Sân / khoảng trống",
            "ref_id": None, "name": name, "campus_pk": camp_id, "campus": camp_name or "",
            "total_sqm": round(area, 1), "unshaded_sqm": round(area, 1),
            "deficit_pct": 100, "shaded_pct": 0, "trees_near": 0, "trees_needed": trees_needed,
            "priority": priority, "color": _PRIORITY_COLOR[priority],
            "surface_temp": sun["surface_temp"], "hour_label": sun["hour_label"],
            "description": desc, "advice": advice,
            "lat": float(lat) if lat else 0.0, "lng": float(lng) if lng else 0.0,
            "geojson": json.loads(gj_str) if gj_str else None, "capacity": None,
        })

    zones.sort(key=lambda z: (_PRIORITY_RANK[z["priority"]], -z["unshaded_sqm"]))
    meta = {
        "hour_label": sun["hour_label"], "air_temp": sun["air_temp"], "lux": sun["lux"],
        "surface_temp": sun["surface_temp"], "note": sun["note"],
        "total_unshaded_sqm": round(sum(z["unshaded_sqm"] for z in zones), 1),
        "total_trees_needed": sum(z["trees_needed"] for z in zones),
    }
    return zones, meta


# ═════════════════════════════════════════════════════════════════
# PHÂN TÍCH MỞ RỘNG: BÃI XE RÂM MÁT, KHOẢNG CÁCH LÂN CẬN, AN TOÀN CÂY & TIẾP CẬN XANH
# ═════════════════════════════════════════════════════════════════

def compute_entity_distances(table_kind, target_wkt, campus_id=None):
    """
    Tính khoảng cách mét chính xác (PostGIS EPSG:32648) từ các đối tượng thuộc `table_kind`
    ('room' | 'parking' | 'green' | 'tree' | 'building') tới hình học mốc `target_wkt` (SRID 4326).
    Trả về dict: {pk: distance_m}.
    """
    if not target_wkt:
        return {}
    srid = METRIC_SRID
    out = {}
    with connection.cursor() as cur:
        if table_kind == "room":
            cur.execute(
                f"""
                SELECT r.room_id,
                       ROUND(ST_Distance(ST_Transform(r.geom, {srid}), ST_Transform(ST_GeomFromText(%s, 4326), {srid}))::numeric, 1)
                FROM map_app_room r
                LEFT JOIN map_app_floor fl ON r.floor_id = fl.floor_id
                LEFT JOIN map_app_building b ON fl.building_id = b.building_id
                WHERE r.geom IS NOT NULL AND (%s IS NULL OR b.campus_id = %s)
                """,
                [target_wkt, campus_id, campus_id],
            )
        elif table_kind == "parking":
            cur.execute(
                f"""
                SELECT p.parking_id,
                       ROUND(ST_Distance(ST_Transform(p.geom, {srid}), ST_Transform(ST_GeomFromText(%s, 4326), {srid}))::numeric, 1)
                FROM map_app_parkingarea p
                WHERE p.geom IS NOT NULL AND (%s IS NULL OR p.campus_id = %s)
                """,
                [target_wkt, campus_id, campus_id],
            )
        elif table_kind == "green":
            cur.execute(
                f"""
                SELECT g.area_id,
                       ROUND(ST_Distance(ST_Transform(g.geom, {srid}), ST_Transform(ST_GeomFromText(%s, 4326), {srid}))::numeric, 1)
                FROM map_app_greenarea g
                WHERE g.geom IS NOT NULL AND (%s IS NULL OR g.campus_id = %s)
                """,
                [target_wkt, campus_id, campus_id],
            )
        elif table_kind == "tree":
            cur.execute(
                f"""
                SELECT t.tree_id,
                       ROUND(ST_Distance(ST_Transform(t.geom, {srid}), ST_Transform(ST_GeomFromText(%s, 4326), {srid}))::numeric, 1)
                FROM map_app_tree t
                WHERE t.geom IS NOT NULL AND (%s IS NULL OR t.campus_id = %s)
                """,
                [target_wkt, campus_id, campus_id],
            )
        elif table_kind == "building":
            cur.execute(
                f"""
                SELECT b.building_id,
                       ROUND(ST_Distance(ST_Transform(b.geom, {srid}), ST_Transform(ST_GeomFromText(%s, 4326), {srid}))::numeric, 1)
                FROM map_app_building b
                WHERE b.geom IS NOT NULL AND (%s IS NULL OR b.campus_id = %s)
                """,
                [target_wkt, campus_id, campus_id],
            )
        else:
            return {}
        for pk, dist in cur.fetchall():
            out[int(pk)] = float(dist or 0.0)
    return out


def analyze_parking_shade(campus_id=None, target_hour=None, now=None):
    """
    Phân tích độ che phủ bóng mát của từng Bãi gửi xe qua PostGIS (ST_Difference / ST_Buffer 5.5m).
    Phục vụ nhu cầu thực tế của sinh viên & giảng viên: 'bãi xe mát buổi trưa', 'bãi gửi xe râm mát',
    'bãi xe ít nắng chiều'.
    """
    srid = METRIC_SRID
    r = 5.5
    sun = _sun_exposure(target_hour, now)
    items = []

    with connection.cursor() as cur:
        cur.execute(
            f"""
            SELECT q.parking_id, q.name, q.campus_id, q.campus_name, q.capacity, q.description,
                   q.image_1, q.image_2, q.image_3,
                   ST_Area(q.pm) AS total_sqm,
                   ST_Area(q.un) AS unshaded_sqm,
                   ST_AsGeoJSON(q.geom4326) AS geojson,
                   ST_Y(ST_Centroid(q.geom4326)) AS lat,
                   ST_X(ST_Centroid(q.geom4326)) AS lng,
                   (SELECT COUNT(*) FROM map_app_tree t
                     WHERE t.geom IS NOT NULL AND t.campus_id = q.campus_id
                       AND ST_DWithin(ST_Transform(t.geom, {srid}), q.pm, 10.0)) AS trees_near
            FROM (
                SELECT p.parking_id, p.name, p.campus_id, c.name AS campus_name,
                       p.capacity, p.description, p.image_1, p.image_2, p.image_3, p.geom AS geom4326, m.pm,
                       ST_CollectionExtract(
                           ST_MakeValid(ST_Difference(m.pm, COALESCE(cn.canopy, ST_GeomFromText('POLYGON EMPTY', {srid})))),
                           3
                       ) AS un
                FROM map_app_parkingarea p
                LEFT JOIN map_app_campus c ON c.campus_id = p.campus_id
                CROSS JOIN LATERAL (SELECT ST_MakeValid(ST_Transform(p.geom, {srid})) AS pm) m
                LEFT JOIN LATERAL (
                    SELECT ST_Union(ST_Buffer(ST_Transform(t.geom, {srid}), {r})) AS canopy
                    FROM map_app_tree t
                    WHERE t.geom IS NOT NULL AND t.campus_id = p.campus_id
                      AND ST_DWithin(ST_Transform(t.geom, {srid}), m.pm, {r})
                ) cn ON TRUE
                WHERE p.geom IS NOT NULL AND (%s IS NULL OR p.campus_id = %s)
            ) q
            ORDER BY q.campus_id, q.parking_id;
            """,
            [campus_id, campus_id],
        )
        rows = cur.fetchall()

    for (pk, name, camp_id, camp_name, cap, desc_raw, img1, img2, img3,
         total, unshaded, gj_str, lat, lng, trees_near) in rows:
        total = float(total or 0.0)
        unshaded = min(total, max(0.0, float(unshaded or 0.0)))
        shaded = max(0.0, total - unshaded)
        shaded_pct = int(round((shaded / total) * 100)) if total > 0 else 0
        trees_near = int(trees_near or 0)

        ratio_shaded = (shaded / total) if total > 0 else 0.0
        eff_temp = round(sun["shade_temp"] * ratio_shaded + sun["surface_temp"] * (1.0 - ratio_shaded), 1)
        cooling_diff = round(sun["surface_temp"] - eff_temp, 1)

        if shaded_pct >= 45 or trees_near >= 6:
            tier = "Cao"
            badge = f"🌳 Râm mát tốt ({shaded_pct}% bóng cây · {trees_near} cây)"
            color = "#15803d"
        elif shaded_pct >= 18 or trees_near >= 2:
            tier = "Trung bình"
            badge = f"🌤️ Có bóng mát đan xen ({shaded_pct}% bóng cây · {trees_near} cây)"
            color = "#0284c7"
        else:
            tier = "Thấp"
            badge = f"☀️ Ít bóng cây ({shaded_pct}% bóng cây · {trees_near} cây)"
            color = "#ea580c"

        env_note = f"{badge} · Bề mặt ~{eff_temp}°C lúc {sun['hour_label']}"
        if cooling_diff >= 1.0:
            env_note += f" (dịu hơn nắng ~{cooling_diff}°C)"

        detail_desc = (
            f"Diện tích {round(total)} m², vùng râm mát {round(shaded)} m² ({shaded_pct}%) nhờ {trees_near} cây lân cận. "
            f"Nhiệt độ ước tính lúc {sun['hour_label']}: ~{eff_temp}°C (dưới tán cây ~{sun['shade_temp']}°C, ngoài nắng ~{sun['surface_temp']}°C)."
        )
        if desc_raw:
            detail_desc = f"{desc_raw} · {detail_desc}"

        items.append({
            "id": pk,
            "name": name,
            "campus_pk": camp_id,
            "campus": camp_name or "",
            "capacity": cap,
            "total_sqm": round(total, 1),
            "shaded_sqm": round(shaded, 1),
            "shaded_pct": shaded_pct,
            "trees_near": trees_near,
            "effective_temp": eff_temp,
            "hour_label": sun["hour_label"],
            "tier": tier,
            "color": color,
            "badge": badge,
            "env_note": env_note,
            "description": detail_desc,
            "lat": float(lat) if lat else 0.0,
            "lng": float(lng) if lng else 0.0,
            "geojson": json.loads(gj_str) if gj_str else None,
            "images": [img1 or None, img2 or None, img3 or None],
        })

    items.sort(key=lambda x: (-x["shaded_pct"], -x["trees_near"], -(x["capacity"] or 0)))
    return items, sun


def analyze_tree_safety_risks(campus_id=None, near_wkt=None, near_name=""):
    """
    Phân tích an toàn cây xanh & ưu tiên cắt tỉa trước mùa mưa bão qua PostGIS:
    Đo khoảng cách thực tế (mét) từ cây cần chăm sóc tới Tòa nhà gần nhất và Bãi xe gần nhất.
    """
    srid = METRIC_SRID
    with connection.cursor() as cur:
        cur.execute(
            f"""
            SELECT t.tree_id, t.species, t.health_status, t.description,
                   t.campus_id, c.name AS campus_name,
                   t.image_1, t.image_2, t.image_3,
                   ST_Y(t.geom) AS lat, ST_X(t.geom) AS lng,
                   (SELECT b.name FROM map_app_building b
                     WHERE b.campus_id = t.campus_id AND b.geom IS NOT NULL
                     ORDER BY ST_Distance(ST_Transform(b.geom, {srid}), ST_Transform(t.geom, {srid})) LIMIT 1) AS near_bld,
                   (SELECT ROUND(ST_Distance(ST_Transform(b.geom, {srid}), ST_Transform(t.geom, {srid}))::numeric, 1)
                      FROM map_app_building b
                     WHERE b.campus_id = t.campus_id AND b.geom IS NOT NULL
                     ORDER BY ST_Distance(ST_Transform(b.geom, {srid}), ST_Transform(t.geom, {srid})) LIMIT 1) AS bld_dist,
                   (SELECT p.name FROM map_app_parkingarea p
                     WHERE p.campus_id = t.campus_id AND p.geom IS NOT NULL
                     ORDER BY ST_Distance(ST_Transform(p.geom, {srid}), ST_Transform(t.geom, {srid})) LIMIT 1) AS near_park,
                   (SELECT ROUND(ST_Distance(ST_Transform(p.geom, {srid}), ST_Transform(t.geom, {srid}))::numeric, 1)
                      FROM map_app_parkingarea p
                     WHERE p.campus_id = t.campus_id AND p.geom IS NOT NULL
                     ORDER BY ST_Distance(ST_Transform(p.geom, {srid}), ST_Transform(t.geom, {srid})) LIMIT 1) AS park_dist
            FROM map_app_tree t
            LEFT JOIN map_app_campus c ON c.campus_id = t.campus_id
            WHERE t.geom IS NOT NULL AND (%s IS NULL OR t.campus_id = %s)
            ORDER BY CASE WHEN t.health_status = 'needs_care' THEN 0 ELSE 1 END, t.tree_id;
            """,
            [campus_id, campus_id],
        )
        rows = cur.fetchall()

    lm_dists = compute_entity_distances("tree", near_wkt, campus_id=campus_id) if near_wkt else {}
    care_rows = [r for r in rows if r[2] == "needs_care"]
    chosen = care_rows if care_rows else rows[:3]

    out = []
    for (pk, species, health, desc, camp_id, camp_name, img1, img2, img3,
         lat, lng, near_bld, bld_dist, near_park, park_dist) in chosen:
        bld_d = float(bld_dist) if bld_dist is not None else 999.0
        park_d = float(park_dist) if park_dist is not None else 999.0
        lm_d = lm_dists.get(int(pk))

        nearest_infra = []
        if near_bld and bld_d <= 35.0:
            nearest_infra.append(f"cách {near_bld} {bld_d:.0f}m")
        if near_park and park_d <= 35.0:
            nearest_infra.append(f"cách {near_park} {park_d:.0f}m")
        infra_str = ", ".join(nearest_infra)

        min_infra_d = min(bld_d, park_d)
        if health == "needs_care" and min_infra_d <= 20.0:
            env_note = f"🚨 ƯU TIÊN CẮT TỈA AN TOÀN ({infra_str}) · Đề xuất kiểm tra cành & gia cố rễ"
            risk_bonus = 300 - int(min_infra_d * 5)
        elif health == "needs_care":
            env_note = f"⚠️ CẦN CHĂM SÓC: Đề xuất kiểm tra và cắt tỉa cành{(' · ' + infra_str) if infra_str else ''}"
            risk_bonus = 150
        else:
            env_note = f"✅ Sinh trưởng ổn định{(' · ' + infra_str) if infra_str else ''}"
            risk_bonus = 0

        if lm_d is not None and near_name:
            env_note = f"📍 Cách {near_name} {lm_d:.0f}m · " + env_note
            risk_bonus += max(0, 200 - int(lm_d * 4))

        out.append({
            "id": int(pk),
            "species": species or "Cây xanh",
            "health_status": health,
            "description": desc or "Cây cần cắt tỉa cành vươn cao, kiểm tra sâu bệnh và gia cố rễ trước mùa mưa bão.",
            "campus_pk": camp_id,
            "campus": camp_name or "",
            "lat": float(lat) if lat else 0.0,
            "lng": float(lng) if lng else 0.0,
            "env_note": env_note,
            "min_infra_dist": min_infra_d,
            "landmark_dist": lm_d,
            "risk_bonus": risk_bonus,
            "images": [img1 or None, img2 or None, img3 or None],
        })

    out.sort(key=lambda x: (-x["risk_bonus"], x["min_infra_dist"]))
    return out


def analyze_green_accessibility_ranking(campus_id=None, target="building", prefer_far=True, floor_height=3.5):
    """
    Xếp hạng Tòa nhà hoặc Phòng học theo khoảng cách tiếp cận Không gian xanh 2D/3D (PostGIS EPSG:32648).
    - prefer_far=True: Tìm tòa nhà / phòng học XA mảng xanh nhất (thiếu tiếp cận xanh).
    - prefer_far=False: Tìm tòa nhà / phòng học GẦN mảng xanh nhất (tiếp cận xanh tốt nhất).
    """
    srid = METRIC_SRID
    items = []
    with connection.cursor() as cur:
        if target == "room":
            cur.execute(
                f"""
                SELECT r.room_id, r.name, r.room_type,
                       fl.floor_id, fl.name AS floor_name, COALESCE(fl.level, 1) AS lvl,
                       b.building_id, b.name AS building_name,
                       c.campus_id, c.name AS campus_name,
                       r.image_1, r.image_2, r.image_3,
                       ST_Y(r.geom) AS lat, ST_X(r.geom) AS lng,
                       (SELECT g.name FROM map_app_greenarea g
                         WHERE g.campus_id = c.campus_id AND g.geom IS NOT NULL
                         ORDER BY ST_Distance(ST_Transform(g.geom, {srid}), ST_Transform(r.geom, {srid})) LIMIT 1) AS green_name,
                       (SELECT ROUND(ST_Distance(ST_Transform(g.geom, {srid}), ST_Transform(r.geom, {srid}))::numeric, 1)
                          FROM map_app_greenarea g
                         WHERE g.campus_id = c.campus_id AND g.geom IS NOT NULL
                         ORDER BY ST_Distance(ST_Transform(g.geom, {srid}), ST_Transform(r.geom, {srid})) LIMIT 1) AS green_dist_m,
                       (SELECT ROUND(ST_Distance(ST_Transform(t.geom, {srid}), ST_Transform(r.geom, {srid}))::numeric, 1)
                          FROM map_app_tree t
                         WHERE t.campus_id = c.campus_id AND t.geom IS NOT NULL
                         ORDER BY ST_Distance(ST_Transform(t.geom, {srid}), ST_Transform(r.geom, {srid})) LIMIT 1) AS tree_dist_m
                FROM map_app_room r
                INNER JOIN map_app_floor fl ON r.floor_id = fl.floor_id
                INNER JOIN map_app_building b ON fl.building_id = b.building_id
                INNER JOIN map_app_campus c ON b.campus_id = c.campus_id
                WHERE r.geom IS NOT NULL AND r.room_type IN ('classroom', 'lab')
                  AND (%s IS NULL OR c.campus_id = %s);
                """,
                [campus_id, campus_id],
            )
            for (rid, rname, rtype, fl_id, fl_name, lvl, bld_id, bld_name,
                 camp_id, camp_name, img1, img2, img3, lat, lng, gname, gdist, tdist) in cur.fetchall():
                horiz = float(gdist) if gdist is not None else 999.0
                vert = max(0, int(lvl or 1) - 1) * float(floor_height)
                dist_3d = round((horiz ** 2 + vert ** 2) ** 0.5, 1)
                tdist_f = float(tdist) if tdist is not None else 999.0
                items.append({
                    "kind": "room",
                    "id": int(rid), "name": rname, "room_type": rtype,
                    "floor_id": int(fl_id), "floor_name": fl_name or f"Tầng {lvl}", "level": int(lvl or 1),
                    "building_id": int(bld_id), "building_name": bld_name,
                    "campus_pk": int(camp_id), "campus": camp_name,
                    "lat": float(lat), "lng": float(lng),
                    "green_name": gname or "Mảng xanh",
                    "horiz_m": horiz, "dist_3d_m": dist_3d, "tree_dist_m": tdist_f,
                    "images": [img1 or None, img2 or None, img3 or None],
                })
            items.sort(key=lambda x: (-x["dist_3d_m"] if prefer_far else x["dist_3d_m"], x["name"]))
        else:
            cur.execute(
                f"""
                SELECT b.building_id, b.name, c.campus_id, c.name AS campus_name,
                       b.image_1, b.image_2, b.image_3,
                       ST_Y(ST_Centroid(b.geom)) AS lat, ST_X(ST_Centroid(b.geom)) AS lng,
                       (SELECT g.name FROM map_app_greenarea g
                         WHERE g.campus_id = c.campus_id AND g.geom IS NOT NULL
                         ORDER BY ST_Distance(ST_Transform(g.geom, {srid}), ST_Transform(ST_Centroid(b.geom), {srid})) LIMIT 1) AS green_name,
                       (SELECT ROUND(ST_Distance(ST_Transform(g.geom, {srid}), ST_Transform(ST_Centroid(b.geom), {srid}))::numeric, 1)
                          FROM map_app_greenarea g
                         WHERE g.campus_id = c.campus_id AND g.geom IS NOT NULL
                         ORDER BY ST_Distance(ST_Transform(g.geom, {srid}), ST_Transform(ST_Centroid(b.geom), {srid})) LIMIT 1) AS green_dist_m,
                       (SELECT ROUND(ST_Distance(ST_Transform(t.geom, {srid}), ST_Transform(ST_Centroid(b.geom), {srid}))::numeric, 1)
                          FROM map_app_tree t
                         WHERE t.campus_id = c.campus_id AND t.geom IS NOT NULL
                         ORDER BY ST_Distance(ST_Transform(t.geom, {srid}), ST_Transform(ST_Centroid(b.geom), {srid})) LIMIT 1) AS tree_dist_m
                FROM map_app_building b
                INNER JOIN map_app_campus c ON b.campus_id = c.campus_id
                WHERE b.geom IS NOT NULL AND (%s IS NULL OR c.campus_id = %s);
                """,
                [campus_id, campus_id],
            )
            for (bid, bname, camp_id, camp_name, img1, img2, img3, lat, lng, gname, gdist, tdist) in cur.fetchall():
                horiz = float(gdist) if gdist is not None else 999.0
                tdist_f = float(tdist) if tdist is not None else 999.0
                items.append({
                    "kind": "building",
                    "id": int(bid), "name": bname,
                    "campus_pk": int(camp_id), "campus": camp_name,
                    "lat": float(lat), "lng": float(lng),
                    "green_name": gname or "Mảng xanh",
                    "horiz_m": horiz, "dist_3d_m": horiz, "tree_dist_m": tdist_f,
                    "images": [img1 or None, img2 or None, img3 or None],
                })
            items.sort(key=lambda x: (-x["horiz_m"] if prefer_far else x["horiz_m"], x["name"]))
    return items

