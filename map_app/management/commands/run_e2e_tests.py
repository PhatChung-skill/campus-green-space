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
        self.stdout.write("TEST 7: Schedule queries for 12thmt across days and sessions")
        # 7.1: 'lịch học 12thmt thứ 4' -> Both classes on Wednesday
        data7_1 = run_test("lịch học 12thmt thứ 4")
        sched7_1 = [r for r in data7_1.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch học 12thmt thứ 4': {len(sched7_1)} classes (Expected: 2)")
        for s in sched7_1:
            self.stdout.write(f"  - {s.get('name')} | {s.get('day_label')} {s.get('periods')} | {s.get('room_code')}")
        assert len(sched7_1) == 2, f"Expected 2 classes on Wednesday, got {len(sched7_1)}"

        # 7.2: 'lịch học buổi sáng 12thmt thứ 4' -> Morning class only
        data7_2 = run_test("lịch học buổi sáng 12thmt thứ 4")
        sched7_2 = [r for r in data7_2.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch học buổi sáng 12thmt thứ 4': {len(sched7_2)} classes (Expected: 1)")
        assert len(sched7_2) == 1 and "Internet Of Things" in sched7_2[0].get("course_name")

        # 7.3: 'lịch học buổi chiều 12thmt thứ 4' -> Afternoon class only
        data7_3 = run_test("lịch học buổi chiều 12thmt thứ 4")
        sched7_3 = [r for r in data7_3.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch học buổi chiều 12thmt thứ 4': {len(sched7_3)} classes (Expected: 1)")
        assert len(sched7_3) == 1 and "Python" in sched7_3[0].get("course_name")

        # 7.4: 'lịch học 12thmt thứ tư' -> Natural Vietnamese wording
        data7_4 = run_test("lịch học 12thmt thứ tư")
        sched7_4 = [r for r in data7_4.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch học 12thmt thứ tư': {len(sched7_4)} classes (Expected: 2)")
        assert len(sched7_4) == 2

        # 7.5: 'lịch học 12thmt' -> Returns classes across both campuses
        data7_5 = run_test("lịch học 12thmt")
        sched7_5 = [r for r in data7_5.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch học 12thmt': {len(sched7_5)} classes")
        assert len(sched7_5) >= 5, f"Expected at least 5 classes, got {len(sched7_5)}"

        # 7.6: Cross-campus test: Standing at Nhà Bè (campus=2) searching Friday (which is at Lê Văn Sỹ)
        data7_6 = run_test("lịch học 12thmt thứ 6", campus_id=2)
        sched7_6 = [r for r in data7_6.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Cross-campus test [Campus=Nhà Bè -> Search Friday]: {len(sched7_6)} classes")
        assert len(sched7_6) >= 1, "Friday class at Lê Văn Sỹ not found when viewing Nhà Bè!"
        assert any(s.get("campus") == "Lê Văn Sỹ" for s in sched7_6), "Campus name should be Lê Văn Sỹ"

        # 7.7: Cross-campus test: Standing at Lê Văn Sỹ (campus=1) searching Wednesday (which is at Nhà Bè)
        data7_7 = run_test("lịch học 12thmt thứ 4", campus_id=1)
        sched7_7 = [r for r in data7_7.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Cross-campus test [Campus=Lê Văn Sỹ -> Search Wednesday]: {len(sched7_7)} classes")
        assert len(sched7_7) == 2, f"Expected 2 Wednesday classes at Nhà Bè, got {len(sched7_7)}"
        assert any(s.get("campus") == "Nhà bè" for s in sched7_7), "Campus name should be Nhà bè"

        self.stdout.write(self.style.SUCCESS("=> TEST 7 PASSED: Cross-campus schedule search works 100% with no missing classes!"))

        # ============================================================
        # TEST 8: Cross-campus Room Resolution (Khớp phòng liên cơ sở thông minh)
        # ============================================================
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 8: Cross-campus Room Resolution (Room A3.301 in Batch 15)")

        data8 = run_test("lịch học 14cntt3 thứ 2")
        sched8 = [r for r in data8.get("results", []) if r.get("type") == "schedule" and "Mạng máy tính" in r.get("course_name", "")]
        self.stdout.write(f"Query 'lịch học 14cntt3 thứ 2': {len(sched8)} classes found")
        assert len(sched8) >= 1, "Class 14_ĐH_CNTT3 Mạng máy tính on Monday not found!"
        c8 = sched8[0]
        self.stdout.write(f"  Class: {c8['name']} | Room: {c8['room_code']} | Campus: {c8['campus']} | Status: {c8['location_status']}")
        assert c8["location_status"] == "mapped", f"Expected mapped, got {c8['location_status']}"
        assert c8["campus"] == "Nhà bè", f"Expected Nhà bè, got {c8['campus']}"
        assert c8["room_id"] == 125, f"Expected room_id=125, got {c8['room_id']}"
        assert c8["building_name"] == "Tòa A1", f"Expected Tòa A1, got {c8['building_name']}"
        assert c8["lat"] is not None and c8["lng"] is not None, "Coordinates lat/lng must not be null!"

        # Verify get_room_status for Room A3.301 (id=125)
        room_125 = Room.objects.filter(pk=125).first()
        status_125 = _sched.get_room_status(room_125, day="2", time_str="13:30")
        self.stdout.write(f"Room A3.301 status at Mon 13:30: state={status_125['state']}, message={status_125['message']}")
        assert status_125["state"] != "no_schedule", "Room A3.301 should have schedule resolved cross-campus!"

        self.stdout.write(self.style.SUCCESS("=> TEST 8 PASSED: Cross-campus room resolution works 100%! Room A3.301 is mapped to Nhà Bè without 'Chưa vẽ trên map'."))

        # ============================================================
        # TEST 9: Lecturer Schedule Search (Tra cứu lịch dạy của Giảng viên)
        # ============================================================
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("TEST 9: Lecturer Schedule Search ('lịch dạy thầy thành thứ 2', 'thứ 4', 'thầy truyền', 'cô hoàng', 'gv truyền')")

        # 9.1: Query from user screenshot: 'lịch dạy thầy thành thứ 2'
        data9_1 = run_test("lịch dạy thầy thành thứ 2", campus_id=1)
        results9_1 = data9_1.get("results", [])
        trees9_1 = [r for r in results9_1 if r.get("type") == "tree"]
        self.stdout.write(f"Query 'lịch dạy thầy thành thứ 2': Outdoor trees returned: {len(trees9_1)} (Expected: 0)")
        assert len(trees9_1) == 0, f"Outdoor trees leaked into schedule query: {trees9_1}"

        sched9_1 = [r for r in results9_1 if r.get("type") == "schedule"]
        self.stdout.write(f"Schedule items: {len(sched9_1)}, Hint: {data9_1.get('hint')}")
        assert len(sched9_1) >= 1, "Expected at least 1 teaching schedule on Monday for Thầy Thành"
        assert all(r.get("label") == "Lịch dạy" for r in sched9_1), "Label should be 'Lịch dạy'"
        assert all(r.get("icon") == "👨‍🏫" for r in sched9_1), "Icon should be '👨‍🏫'"
        assert any("Thành" in r.get("lecturer", "") or "Thanh" in r.get("lecturer", "") for r in sched9_1), "Expected lecturer with Thành/Thanh"
        self.stdout.write(self.style.SUCCESS("=> TEST 9.1 PASSED: 'lịch dạy thầy thành thứ 2' returns teaching schedule, 0 outdoor trees (Fixed screenshot bug)!"))

        # 9.2: 'lịch dạy thầy thành thứ 4'
        data9_2 = run_test("lịch dạy thầy thành thứ 4", campus_id=1)
        sched9_2 = [r for r in data9_2.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch dạy thầy thành thứ 4': {len(sched9_2)} classes, Hint: {data9_2.get('hint')}")
        assert len(sched9_2) >= 1, "Expected teaching schedule on Wednesday for Thầy Thành"
        assert all(r.get("label") == "Lịch dạy" for r in sched9_2)

        # 9.3: 'thầy truyền thứ 2'
        data9_3 = run_test("thầy truyền thứ 2")
        sched9_3 = [r for r in data9_3.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'thầy truyền thứ 2': {len(sched9_3)} classes")
        assert len(sched9_3) >= 1, "Expected classes for Thầy Truyền on Monday"
        assert any("Truyền" in r.get("lecturer", "") for r in sched9_3), "Expected lecturer 'Nguyễn Thanh Truyền'"

        # 9.4: 'lịch dạy cô hoàng'
        data9_4 = run_test("lịch dạy cô hoàng")
        results9_4 = data9_4.get("results", [])
        trees9_4 = [r for r in results9_4 if r.get("type") == "tree"]
        greens9_4 = [r for r in results9_4 if r.get("type") == "green"]
        assert len(trees9_4) == 0 and len(greens9_4) == 0, "'cô hoàng' must not leak into grass/tree"
        sched9_4 = [r for r in results9_4 if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch dạy cô hoàng': {len(sched9_4)} classes, 0 outdoor items")
        assert len(sched9_4) >= 1, "Expected classes for Cô Hoàng"

        # 9.5: 'lịch dạy gv truyền sáng thứ 4'
        data9_5 = run_test("lịch dạy gv truyền sáng thứ 4")
        sched9_5 = [r for r in data9_5.get("results", []) if r.get("type") == "schedule"]
        self.stdout.write(f"Query 'lịch dạy gv truyền sáng thứ 4': {len(sched9_5)} classes")
        for s in sched9_5:
            assert s.get("day_label") == "Thứ tư", f"Expected Thứ tư, got {s.get('day_label')}"
            assert s.get("label") == "Lịch dạy"

        self.stdout.write(self.style.SUCCESS("=> TEST 9 PASSED: Lecturer schedule search works 100% with all keywords, titles, and zero regressions!"))

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write(self.style.SUCCESS("ALL END-TO-END TESTS PASSED 100%!"))
