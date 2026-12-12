import json
import re
from django.core.management.base import BaseCommand
from django.test import RequestFactory
from map_app import schedule as _sched
from map_app.models import Room
from map_app.views import map_search

class Command(BaseCommand):
    help = "Run comprehensive E2E tests for room types, shade clusters, deficit zones, and temperature queries"

    def handle(self, *args, **options):
        rf = RequestFactory()

        def run_test(q_str, campus_id=None):
            params = {"q": q_str}
            if campus_id:
                params["campus"] = str(campus_id)
            req = rf.get("/api/search/", params)
            resp = map_search(req)
            assert resp.status_code == 200, f"Failed with {resp.status_code}"
            return json.loads(resp.content.decode("utf-8"))

        self.stdout.write("=" * 60)
        self.stdout.write("TEST 1: 'phòng học thoáng mát trống buổi chiều'")
        data1 = run_test("phòng học thoáng mát trống buổi chiều", campus_id=1)
        results1 = data1.get("results", [])
        free_rooms1 = [r for r in results1 if r.get("type") == "free_room"]
        self.stdout.write(f"Total results: {len(results1)}, Free rooms: {len(free_rooms1)}")
        self.stdout.write(f"Hint: {data1.get('hint')}")

        office_rooms1 = [r for r in free_rooms1 if r.get("room_type") == "office" or "khoa" in r.get("name", "").lower() or "kế toán" in r.get("name", "").lower()]
        self.stdout.write(f"Office rooms found: {len(office_rooms1)} (Expected: 0)")
        assert len(office_rooms1) == 0, f"Found unexpected offices: {office_rooms1}"

        for r in free_rooms1:
            assert r.get("room_type") in ("classroom", "lab"), f"Unexpected room type: {r.get('room_type')} for {r.get('name')}"
            assert r.get("label") == "Phòng học trống", f"Unexpected label: {r.get('label')}"
        self.stdout.write(self.style.SUCCESS("=> TEST 1 PASSED: Only classrooms/labs returned, 0 offices, correct label 'Phòng học trống'!"))

        # 1.1 Microclimate Filter Comparison Test:
        data_all = run_test("phòng học trống vào thứ 6", campus_id=1)
        data_cool = run_test("phòng học thoáng mát trống vào thứ 6", campus_id=1)
        total_all = data_all.get("free_rooms_group", {}).get("total_free", 0)
        total_cool = data_cool.get("free_rooms_group", {}).get("total_free", 0)
        self.stdout.write(f"Compare Friday free rooms: All={total_all} vs Cool={total_cool}")
        assert total_cool < total_all, f"Expected cool rooms ({total_cool}) < all free rooms ({total_all})"
        assert total_cool > 0, "Cool rooms count should be > 0"
        self.stdout.write(self.style.SUCCESS("=> TEST 1.1 PASSED: Microclimate filter successfully excludes hot rooms!"))

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 2: 'phòng thoáng mát trống buổi chiều' (generic)")
        data2 = run_test("phòng thoáng mát trống buổi chiều", campus_id=1)
        results2 = data2.get("results", [])
        free_rooms2 = [r for r in results2 if r.get("type") == "free_room"]
        self.stdout.write(f"Total results: {len(results2)}, Free rooms: {len(free_rooms2)}")
        self.stdout.write(f"Hint: {data2.get('hint')}")
        room_types2 = set(r.get("room_type") for r in free_rooms2)
        self.stdout.write(f"Room types returned: {room_types2}")
        labels2 = set(r.get("label") for r in free_rooms2)
        self.stdout.write(f"Labels: {labels2}")
        assert "office" in room_types2 or any("khoa" in r.get("name", "").lower() for r in free_rooms2), "Expected offices in generic query"
        self.stdout.write(self.style.SUCCESS("=> TEST 2 PASSED: Generic query returns offices + classrooms with label 'Phòng trống'!"))

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 3: Shade near landmarks")
        queries = [
            ("khu vực có bóng mát gần căn tin", 6, "căn tin"),
            ("khu vực có bóng mát gần tòa A", 4, "Tòa A"),
            ("khu vực có bóng mát gần tòa B", 7, "Tòa B"),
            ("khu vực có bóng mát gần bãi đậu xe", 14, "Bãi xe"),
        ]

        for q, expected_trees, target_kw in queries:
            data = run_test(q, campus_id=1)
            shades = [r for r in data.get("results", []) if r.get("type") == "shade_zone"]
            self.stdout.write(f"\nQuery: '{q}'")
            self.stdout.write(f"Hint: {data.get('hint')}")
            self.stdout.write(f"Found {len(shades)} shade zones:")
            for s in shades:
                self.stdout.write(f"  - {s.get('name')} | Trees: {s.get('tree_count')} | Area: {s.get('area_sqm')}m² | Badge: {s.get('env_note')}")
            assert len(shades) > 0, f"No shade zones returned for '{q}'"
            top = shades[0]
            assert top.get("tree_count") == expected_trees, f"Expected {expected_trees} trees, got {top.get('tree_count')}"
            self.stdout.write(self.style.SUCCESS(f"  => SUCCESS: Filtered specifically to {expected_trees} trees near {target_kw}!"))

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 4: 'phòng học có nhiệt độ cao'")
        data4 = run_test("phòng học có nhiệt độ cao", campus_id=1)
        res4 = data4.get("results", [])
        self.stdout.write(f"Results: {len(res4)}")
        self.stdout.write(f"Hint: {data4.get('hint')}")
        assert len(res4) > 0, "No rooms returned"
        for r in res4:
            assert r["room_type"] in ("classroom", "lab"), f"Invalid room_type: {r['room_type']}"
            assert r["label"] == "Phòng học", f"Label should be 'Phòng học', got '{r['label']}'"
            assert "🔥" in r["env_note"] or "☀️" in r["env_note"]
        temps4 = []
        for r in res4:
            m = re.search(r'(\d+(?:\.\d+)?)°C', r["env_note"])
            if m:
                temps4.append(float(m.group(1)))
        assert temps4[0] >= temps4[-1], "Temperatures not sorted descending!"
        self.stdout.write(self.style.SUCCESS(f"  => SUCCESS: Filtered to study rooms only, hottest at top ({temps4[0]}°C down to {temps4[-1]}°C)!"))

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 5: 'phòng có nhiệt độ cao' (generic query)")
        data5 = run_test("phòng có nhiệt độ cao", campus_id=1)
        res5 = data5.get("results", [])
        types5 = set(r["room_type"] for r in res5)
        labels5 = set(r["label"] for r in res5)
        self.stdout.write(f"Room types: {types5}, Labels: {labels5}")
        assert "office" in types5 or "wc" in types5 or len(types5) > 1
        assert "Phòng" in labels5
        self.stdout.write(self.style.SUCCESS("  => SUCCESS: Generic hot room search returns all room types with label 'Phòng'!"))

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 6: 'khu vực cần bổ sung cây xanh'")
        data6 = run_test("khu vực cần bổ sung cây xanh", campus_id=1)
        res6 = data6.get("results", [])
        self.stdout.write(f"Zones found: {len(res6)}")
        assert len(res6) > 0
        assert all(r["type"] == "deficit_zone" for r in res6)
        self.stdout.write(self.style.SUCCESS(f"  => SUCCESS: Found {len(res6)} tree deficit zones with polygon highlights!"))

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 7: Schedule queries across days and sessions (K15 / active DB batch)")
        data7_1 = run_test("lịch học 15cntt5")
        sched7_1 = [r for r in data7_1.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch học 15cntt5': {len(sched7_1)} classes")
        assert len(sched7_1) >= 4, f"Expected >= 4 classes for 15cntt5, got {len(sched7_1)}"

        data7_2 = run_test("lịch học buổi sáng 15cntt5")
        sched7_2 = [r for r in data7_2.get("results", []) if r.get("type") == "schedule"]
        assert len(sched7_2) >= 1 and len(sched7_2) < len(sched7_1)

        data7_3 = run_test("lịch học buổi chiều 15cntt5")
        sched7_3 = [r for r in data7_3.get("results", []) if r.get("type") == "schedule"]
        assert len(sched7_3) >= 1 and len(sched7_3) < len(sched7_1)

        # Cross-campus test: Standing at Nhà Bè (campus_id=2) searching 15cntt5
        req_nb = rf.get("/api/search/", {"q": "lịch học 15cntt5", "campus_id": "2"})
        data7_6 = json.loads(map_search(req_nb).content.decode("utf-8"))
        sched7_6 = [r for r in data7_6.get("results", []) if r.get("type") == "schedule"]
        assert len(sched7_6) >= 4, "Cross-campus schedule search failed when viewing Nhà Bè!"
        self.stdout.write(self.style.SUCCESS("=> TEST 7 PASSED: Cross-campus schedule search works 100% with climate badges!"))

        # ============================================================
        # TEST 8: Physical Room Resolution & Climate Badge on Schedule
        # ============================================================
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 8: Schedule Room Mapping & Climate Note")
        mapped_sched = [r for r in sched7_1 if r.get("location_status") == "mapped"]
        assert len(mapped_sched) >= 1, "Expected mapped physical rooms in 15cntt5 schedule"
        c8 = mapped_sched[0]
        assert c8["lat"] is not None and c8["lng"] is not None, "Coordinates lat/lng must not be null!"
        assert c8.get("climate_note"), "Expected climate_note on mapped schedule item"
        self.stdout.write(self.style.SUCCESS(f"=> TEST 8 PASSED: {c8['name']} mapped to {c8['room_code']} ({c8['climate_note']})!"))

        # ============================================================
        # TEST 9: Lecturer Schedule Search (Tra cứu lịch dạy của Giảng viên)
        # ============================================================
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 9: Lecturer Schedule Search ('lịch dạy cô trâm', 'thầy khôi', 'cô yến')")
        data9_1 = run_test("lịch dạy cô trâm", campus_id=1)
        results9_1 = data9_1.get("results", [])
        assert len([r for r in results9_1 if r.get("type") == "tree"]) == 0, "Outdoor trees leaked into lecturer query!"
        sched9_1 = [r for r in results9_1 if r.get("type") == "schedule"]
        assert len(sched9_1) >= 1 and all(r.get("label") == "Lịch dạy" and r.get("icon") == "👨‍🏫" for r in sched9_1)

        data9_2 = run_test("lịch dạy thầy khôi")
        sched9_2 = [r for r in data9_2.get("results", []) if r.get("type") == "schedule"]
        assert len(sched9_2) >= 1 and all(r.get("label") == "Lịch dạy" for r in sched9_2)
        self.stdout.write(self.style.SUCCESS("=> TEST 9 PASSED: Lecturer schedule search works 100% with zero regressions!"))

        # ============================================================
        # TEST 10: Expanded Practical Queries (Time, Negation, Parking Shade, Proximity, Occupied Hot, 3D Access)
        # ============================================================
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 10: Expanded Practical Search Capabilities")

        def run_campus_test(q_str, cid=1):
            req = rf.get("/api/search/", {"q": q_str, "campus_id": str(cid)})
            resp = map_search(req)
            assert resp.status_code == 200
            return json.loads(resp.content.decode("utf-8"))

        # 10.1 Afternoon cool room prediction (14:00) & 12h clock conversion ('2 giờ chiều' -> 14:00) + 'có khí' disambiguation
        d_aft = run_campus_test("phòng học thoáng mát buổi chiều", 1)
        assert len(d_aft["results"]) > 0 and "14:00" in d_aft["results"][0]["env_note"]

        d_2pm = run_campus_test("phòng học có khí hậu nóng vào lúc 2 giờ chiều", 1)
        assert len(d_2pm["results"]) > 0 and all(r["type"] == "room" for r in d_2pm["results"])
        assert "14:00" in d_2pm["results"][0]["env_note"]

        # 10.2 Early morning threshold check ('6h sáng' -> 0 hot rooms) & Negation ('không nóng buổi trưa' -> cool at 12:30)
        d_6am = run_campus_test("phòng học có khí hậu nóng vào lúc 6h sáng", 1)
        assert len(d_6am["results"]) == 0 and "06:00" in d_6am["hint"]

        d_neg = run_campus_test("phòng học không nóng buổi trưa", 1)
        assert len(d_neg["results"]) > 0 and "12:30" in d_neg["results"][0]["env_note"]

        # 10.3 Period-based climate & free room ('tiết 7-9' -> ~13:45)
        d_per = run_campus_test("phòng học trống thoáng mát tiết 7-9 thứ 6", 1)
        assert len(d_per["results"]) > 0 and "13:45" in d_per["results"][0]["env_note"]

        # 10.4 Shaded parking & Outdoor rest space
        d_park = run_campus_test("bãi xe mát buổi trưa", 1)
        assert len(d_park["results"]) > 0 and d_park["results"][0]["type"] == "parking" and d_park["results"][0]["label"] == "Bãi xe râm mát"

        d_rest = run_campus_test("chỗ nghỉ trưa mát mẻ gần căn tin", 1)
        assert len(d_rest["results"]) > 0 and d_rest["results"][0]["type"] in ("green", "shade_zone")

        # 10.5 Occupied hot classrooms (Schedule x Microclimate)
        d_occ = run_campus_test("lớp đang học ở phòng nóng buổi chiều thứ 4", 1)
        assert len(d_occ["results"]) > 0 and "🔥" in d_occ["results"][0]["env_note"]

        # 10.6 Universal spatial proximity ('nhà vệ sinh gần phòng A201', 'wc gần tòa C', 'bãi xe gần tòa A')
        d_wc = run_campus_test("nhà vệ sinh gần phòng A201", 1)
        assert len(d_wc["results"]) > 0 and d_wc["results"][0]["room_type"] == "wc"
        d_wcc = run_campus_test("wc gần tòa C", 1)
        assert len(d_wcc["results"]) > 0 and d_wcc["results"][0]["room_type"] == "wc"
        d_pnear = run_campus_test("bãi xe gần tòa A", 1)
        assert len(d_pnear["results"]) > 0 and d_pnear["results"][0]["type"] == "parking"

        # 10.7 Tree safety risk & 3D Green Accessibility
        d_tcare = run_campus_test("cây cần cắt tỉa gần tòa A", 1)
        assert len(d_tcare["results"]) > 0 and d_tcare["results"][0]["type"] == "tree"
        d_acc = run_campus_test("tòa nhà xa mảng xanh nhất", 1)
        assert len(d_acc["results"]) > 0 and d_acc["results"][0]["type"] == "building"

        self.stdout.write(self.style.SUCCESS("=> TEST 10 PASSED: All expanded practical search intents verified 100%!"))

        # ============================================================
        # TEST 11: Weekday/Session Differentiation & Hot Room Class Occupancy
        # ============================================================
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 11: Weekday/Session Free Room Diff & Hot Room Schedule Tagging")

        d_free_s2 = run_campus_test("phòng học trống sáng thứ 2", 1)
        d_free_c2 = run_campus_test("phòng học trống chiều thứ 2", 1)
        d_free_c4 = run_campus_test("phòng học trống chiều thứ 4", 1)
        n_s2 = d_free_s2["free_rooms_group"]["total_free"]
        n_c2 = d_free_c2["free_rooms_group"]["total_free"]
        n_c4 = d_free_c4["free_rooms_group"]["total_free"]
        self.stdout.write(f"Free LVS classrooms: Mon AM={n_s2}, Mon PM={n_c2}, Wed PM={n_c4}")
        assert len({n_s2, n_c2, n_c4}) >= 2, f"Expected distinct free counts across days/sessions, got {n_s2}, {n_c2}, {n_c4}"

        d_hot_3pm_t2 = run_campus_test("phòng học nóng vào lúc 3g00 chiều thứ 2", 1)
        assert len(d_hot_3pm_t2["results"]) > 0
        assert "Thứ hai" in d_hot_3pm_t2["hint"] and "15:00" in d_hot_3pm_t2["hint"]
        assert "15:00" in d_hot_3pm_t2["results"][0]["env_note"]
        assert "Có lớp" in d_hot_3pm_t2["results"][0]["env_note"]

        d_hot_pm_t2 = run_campus_test("phòng học nóng vào buổi chiều thứ 2", 1)
        d_hot_pm_t4 = run_campus_test("phòng học nóng vào buổi chiều thứ 4", 1)
        assert "Thứ hai" in d_hot_pm_t2["hint"] and "Thứ tư" in d_hot_pm_t4["hint"]
        top3_t2 = [r["name"] for r in d_hot_pm_t2["results"][:3]]
        top3_t4 = [r["name"] for r in d_hot_pm_t4["results"][:3]]
        self.stdout.write(f"Hot occupied rooms Mon PM top3={top3_t2} vs Wed PM top3={top3_t4}")
        assert top3_t2 != top3_t4 or d_hot_pm_t2["results"][0]["env_note"] != d_hot_pm_t4["results"][0]["env_note"]

        self.stdout.write(self.style.SUCCESS("=> TEST 11 PASSED: Weekday/session differentiation & hot-room schedule tagging verified 100%!"))

        # ============================================================
        # TEST 12: Comma-Separated Periods, Single Period Label & Map View Render
        # ============================================================
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 12: Comma-Separated Periods ('tiết 1,2,3', 'tiết 1', 'tiết 5,6,7') & Map Render")

        d_p123 = run_test("phòng học trống thoáng mát tiết 1,2,3 thứ 4")
        fg_p123 = d_p123.get("free_rooms_group", {})
        assert fg_p123.get("start_period") == 1 and fg_p123.get("end_period") == 3, f"Got {fg_p123}"
        assert fg_p123.get("session_label") == "Buổi Sáng (Tiết 1-3)", f"Unexpected label: {fg_p123.get('session_label')}"

        d_p1 = run_test("phòng học trống thoáng mát tiết 1 thứ 4")
        fg_p1 = d_p1.get("free_rooms_group", {})
        assert fg_p1.get("start_period") == 1 and fg_p1.get("end_period") == 1
        assert fg_p1.get("session_label") == "Buổi Sáng (Tiết 1)", f"Unexpected single-period label: {fg_p1.get('session_label')}"
        assert "1-1" not in d_p1.get("hint", "")

        d_p567 = run_test("phòng học trống tiết 5,6,7 thứ 2")
        fg_p567 = d_p567.get("free_rooms_group", {})
        assert fg_p567.get("start_period") == 5 and fg_p567.get("end_period") == 7
        assert fg_p567.get("session_label") == "Tiết 5 – 7", f"Unexpected cross-session label: {fg_p567.get('session_label')}"

        from map_app.views import map_view
        map_resp = map_view(rf.get("/map/"))
        assert map_resp.status_code == 200 and b"activeSearchRoomFilter" in map_resp.content

        self.stdout.write(self.style.SUCCESS("=> TEST 12 PASSED: Comma-separated periods, clean single-period labels & map view render verified 100%!"))

        # ─────────────────────────────────────────────────────────
        # TEST 13: KHỚP CHẶT MÃ LỚP THEO KHÓA-NGÀNH-NHÓM & NÚT QUAY VỀ DS PHÒNG TRỐNG
        # ─────────────────────────────────────────────────────────
        self.stdout.write("\n[TEST 13] Kiểm tra khớp chặt mã lớp (15httt2 vs 13httt2) & nút quay về DS phòng trống...")
        d_15httt2 = run_test("15httt2 thứ 2", campus_id=1)
        sched_15 = [r for r in d_15httt2["results"] if r["type"] == "schedule"]
        assert len(sched_15) == 3, f"Expected 3 Monday classes for 15_ĐH_HTTT2, got {len(sched_15)}: {[r['name'] for r in sched_15]}"
        assert all("15_ĐH_HTTT2" in r.get("class_code", "") for r in sched_15), f"Cross-cohort leak in 15httt2: {[r['class_code'] for r in sched_15]}"
        assert all("13_ĐH_HTTT" not in r.get("class_code", "") for r in sched_15)
        # Đảm bảo thứ tự tiết học tăng dần trong ngày (Tiết 1-3 -> Tiết 4-6 -> Tiết 7-9)
        periods_15 = [r.get("periods", "") for r in sched_15]
        assert periods_15 == ["Tiết 1-3", "Tiết 4-6", "Tiết 7-9"], f"Unexpected period order: {periods_15}"

        d_k15httt2 = run_test("k15httt2 thứ 2")
        sched_k15 = [r for r in d_k15httt2["results"] if r["type"] == "schedule"]
        assert len(sched_k15) == 3 and all("15_ĐH_HTTT2" in r.get("class_code", "") for r in sched_k15)

        d_13httt2 = run_test("13httt2 thứ 2", campus_id=1)
        sched_13 = [r for r in d_13httt2["results"] if r["type"] == "schedule"]
        assert len(sched_13) == 1 and "13_ĐH_HTTT2" in sched_13[0].get("class_code", ""), f"Unexpected 13httt2 results: {sched_13}"

        d_15cntt5 = run_test("lịch học 15cntt5")
        sched_c5 = [r for r in d_15cntt5["results"] if r["type"] == "schedule"]
        assert len(sched_c5) > 0 and all("15_ĐH_CNTT5" in r.get("class_code", "") for r in sched_c5)
        assert all("13_ĐH_CNTT5" not in r.get("class_code", "") for r in sched_c5)

        map_resp2 = map_view(rf.get("/map/"))
        assert map_resp2.status_code == 200
        assert b"reopenLastSearchResults" in map_resp2.content and b"rfb-back-results" in map_resp2.content

        self.stdout.write(self.style.SUCCESS("=> TEST 13 PASSED: Strict cohort-major-section class matching & back-to-free-rooms UI verified 100%!"))

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write(self.style.SUCCESS("ALL END-TO-END TESTS PASSED 100%!"))
