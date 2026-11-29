from django.conf import settings
from django.contrib.gis.db import models
from django.core.validators import MinValueValidator

# ==========================================
# NHÓM 1: KHÔNG GIAN HẠ TẦNG (INFRASTRUCTURE)
# ==========================================

class Campus(models.Model):
    campus_id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255, unique=True, verbose_name="Tên cơ sở")
    geom = models.PolygonField(srid=4326, verbose_name="Ranh giới khuôn viên")
    image_1 = models.ImageField(upload_to="campus/", blank=True, null=True, verbose_name="Hình 1")
    image_2 = models.ImageField(upload_to="campus/", blank=True, null=True, verbose_name="Hình 2")
    image_3 = models.ImageField(upload_to="campus/", blank=True, null=True, verbose_name="Hình 3")

    def __str__(self):
        return self.name

class Building(models.Model):
    building_id = models.AutoField(primary_key=True)
    campus = models.ForeignKey(Campus, on_delete=models.CASCADE, related_name='buildings')
    name = models.CharField(max_length=255, verbose_name="Tên tòa nhà")
    geom = models.PolygonField(srid=4326, verbose_name="Hình dạng tòa nhà")
    image_1 = models.ImageField(upload_to="building/", blank=True, null=True, verbose_name="Hình 1")
    image_2 = models.ImageField(upload_to="building/", blank=True, null=True, verbose_name="Hình 2")
    image_3 = models.ImageField(upload_to="building/", blank=True, null=True, verbose_name="Hình 3")

    class Meta:
        unique_together = [('campus', 'name')]
        verbose_name = "Tòa nhà"
        verbose_name_plural = "Tòa nhà"

    def __str__(self):
        return f"{self.name} - {self.campus.name}"

class Floor(models.Model):
    floor_id = models.AutoField(primary_key=True)
    building = models.ForeignKey(Building, on_delete=models.CASCADE, related_name='floors')
    level = models.IntegerField(
        verbose_name="Cấp độ tầng",
        validators=[MinValueValidator(0, message="Cấp độ tầng không được là số âm.")],
    )
    name = models.CharField(max_length=255, verbose_name="Tên tầng")
    geom = models.PolygonField(srid=4326, verbose_name="Ranh giới tầng")
    blueprint_url = models.TextField(blank=True, null=True, verbose_name="Link bản vẽ mặt bằng")

    class Meta:
        unique_together = [('building', 'level')]
        verbose_name = "Tầng"
        verbose_name_plural = "Các tầng"

    def __str__(self):
        return f"{self.name} ({self.building.name})"

class Room(models.Model):
    ROOM_TYPES = [
        ('classroom', 'Phòng học'),
        ('lab', 'Phòng thực hành / Lab'),
        ('wc', 'Nhà vệ sinh'),
        ('office', 'Văn phòng'),
    ]
    room_id = models.AutoField(primary_key=True)
    floor = models.ForeignKey(Floor, on_delete=models.CASCADE, related_name='rooms')
    name = models.CharField(max_length=255, verbose_name="Tên phòng")
    room_type = models.CharField(max_length=50, choices=ROOM_TYPES, verbose_name="Loại phòng")
    description = models.TextField(blank=True, verbose_name="Mô tả")
    geom = models.PointField(srid=4326, verbose_name="Tọa độ phòng")
    image_1 = models.ImageField(upload_to="room/", blank=True, null=True, verbose_name="Hình 1")
    image_2 = models.ImageField(upload_to="room/", blank=True, null=True, verbose_name="Hình 2")
    image_3 = models.ImageField(upload_to="room/", blank=True, null=True, verbose_name="Hình 3")

    class Meta:
        unique_together = [('floor', 'name')]
        verbose_name = "Phòng"
        verbose_name_plural = "Các phòng"

    def __str__(self):
        return self.name

class ParkingArea(models.Model):
    parking_id = models.AutoField(primary_key=True)
    campus = models.ForeignKey(Campus, on_delete=models.CASCADE, related_name='parkings')
    name = models.CharField(max_length=255, verbose_name="Tên bãi xe")
    capacity = models.IntegerField(verbose_name="Sức chứa dự kiến", blank=True, null=True)
    description = models.TextField(blank=True, verbose_name="Mô tả")
    geom = models.PolygonField(srid=4326, verbose_name="Ranh giới bãi xe")
    image_1 = models.ImageField(upload_to="parking/", blank=True, null=True, verbose_name="Hình 1")
    image_2 = models.ImageField(upload_to="parking/", blank=True, null=True, verbose_name="Hình 2")
    image_3 = models.ImageField(upload_to="parking/", blank=True, null=True, verbose_name="Hình 3")

    class Meta:
        unique_together = [('campus', 'name')]
        verbose_name = "Bãi xe"
        verbose_name_plural = "Bãi xe"

    def __str__(self):
        return self.name

# ==========================================
# NHÓM 2: KHÔNG GIAN SINH THÁI (GREEN SPACE)
# ==========================================

class GreenArea(models.Model):
    GREEN_TYPES = [
        ('grass', 'Thảm cỏ'),
        ('garden', 'Vườn hoa / Cây cảnh'),
    ]
    area_id = models.AutoField(primary_key=True)
    campus = models.ForeignKey(Campus, on_delete=models.CASCADE, related_name='green_areas')
    name = models.CharField(max_length=255, verbose_name="Tên khu vực xanh")
    type = models.CharField(max_length=50, choices=GREEN_TYPES, verbose_name="Loại mảng xanh")
    description = models.TextField(blank=True, verbose_name="Mô tả")
    geom = models.PolygonField(srid=4326, verbose_name="Diện tích phủ xanh")
    image_1 = models.ImageField(upload_to="greenarea/", blank=True, null=True, verbose_name="Hình 1")
    image_2 = models.ImageField(upload_to="greenarea/", blank=True, null=True, verbose_name="Hình 2")
    image_3 = models.ImageField(upload_to="greenarea/", blank=True, null=True, verbose_name="Hình 3")

    class Meta:
        unique_together = [('campus', 'name')]
        verbose_name = "Mảng xanh"
        verbose_name_plural = "Mảng xanh"

    def __str__(self):
        return self.name

class Tree(models.Model):
    HEALTH_STATUS = [
        ('good', 'Phát triển tốt'),
        ('needs_care', 'Cần chăm sóc / Cắt tỉa'),
    ]
    tree_id = models.AutoField(primary_key=True)
    campus = models.ForeignKey(Campus, on_delete=models.CASCADE, related_name='trees')
    species = models.CharField(max_length=255, verbose_name="Giống cây")
    health_status = models.CharField(max_length=50, choices=HEALTH_STATUS, verbose_name="Tình trạng")
    description = models.TextField(blank=True, verbose_name="Mô tả")
    geom = models.PointField(srid=4326, verbose_name="Tọa độ gốc cây")
    image_1 = models.ImageField(upload_to="tree/", blank=True, null=True, verbose_name="Hình 1")
    image_2 = models.ImageField(upload_to="tree/", blank=True, null=True, verbose_name="Hình 2")
    image_3 = models.ImageField(upload_to="tree/", blank=True, null=True, verbose_name="Hình 3")

    def __str__(self):
        return f"Cây {self.species} - ID: {self.tree_id}"


# ==========================================
# NHÓM 2B: DỮ LIỆU MÔI TRƯỜNG ĐỘNG (IoT SIMULATOR)
# ==========================================

class EnvironmentLog(models.Model):
    """
    Bản ghi chỉ số môi trường của MỘT đối tượng không gian (Room / GreenArea / Campus).
    Mỗi bản ghi chỉ trỏ tới đúng 1 đối tượng (ràng buộc CheckConstraint bên dưới).
    Chỉ giữ tối đa ENV_LOG_WINDOW bản ghi mới nhất cho mỗi đối tượng (cửa sổ trượt),
    việc dọn dẹp thực hiện trong map_app/environment.py.
    Xóa đối tượng không gian => log của nó tự xóa (log là dữ liệu tạm, không cần giữ).
    """
    campus = models.ForeignKey(Campus, on_delete=models.CASCADE, null=True, blank=True, related_name="env_logs")
    green_area = models.ForeignKey(GreenArea, on_delete=models.CASCADE, null=True, blank=True, related_name="env_logs")
    room = models.ForeignKey(Room, on_delete=models.CASCADE, null=True, blank=True, related_name="env_logs")
    temperature = models.FloatField(verbose_name="Nhiệt độ (°C)")
    humidity = models.FloatField(verbose_name="Độ ẩm (%)")
    light_intensity = models.FloatField(verbose_name="Cường độ ánh sáng (Lux)")
    recorded_at = models.DateTimeField(db_index=True, verbose_name="Thời điểm ghi")

    class Meta:
        ordering = ("-recorded_at", "-id")
        verbose_name = "Nhật ký môi trường"
        verbose_name_plural = "Nhật ký môi trường"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(room__isnull=False, green_area__isnull=True, campus__isnull=True)
                    | models.Q(room__isnull=True, green_area__isnull=False, campus__isnull=True)
                    | models.Q(room__isnull=True, green_area__isnull=True, campus__isnull=False)
                ),
                name="env_log_exactly_one_target",
            ),
            models.CheckConstraint(
                condition=models.Q(humidity__gte=0, humidity__lte=100),
                name="env_log_humidity_0_100",
            ),
            models.CheckConstraint(
                condition=models.Q(light_intensity__gte=0),
                name="env_log_light_non_negative",
            ),
        ]
        indexes = [
            models.Index(fields=["room", "-recorded_at"], name="envlog_room_time_idx"),
            models.Index(fields=["green_area", "-recorded_at"], name="envlog_green_time_idx"),
            models.Index(fields=["campus", "-recorded_at"], name="envlog_campus_time_idx"),
        ]

    @property
    def target_kind(self):
        if self.room_id:
            return "room"
        if self.green_area_id:
            return "green_area"
        return "campus"

    def __str__(self):
        return f"{self.target_kind} · {self.temperature:.1f}°C · {self.recorded_at:%H:%M:%S}"



# ==========================================
# NHÓM 3: NGƯỜI DÙNG & VAI TRÒ
# ==========================================

class Role(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Tên vai trò")
    description = models.TextField(blank=True, verbose_name="Mô tả")
    is_system = models.BooleanField(default=False, verbose_name="Vai trò hệ thống")

    can_access_portal = models.BooleanField(default=False, verbose_name="Truy cập trang quản lý")

    can_view_users = models.BooleanField(default=False, verbose_name="Xem người dùng")
    can_add_users = models.BooleanField(default=False, verbose_name="Thêm người dùng")
    can_change_users = models.BooleanField(default=False, verbose_name="Sửa người dùng")
    can_delete_users = models.BooleanField(default=False, verbose_name="Xóa người dùng")

    can_view_roles = models.BooleanField(default=False, verbose_name="Xem vai trò")
    can_add_roles = models.BooleanField(default=False, verbose_name="Thêm vai trò")
    can_change_roles = models.BooleanField(default=False, verbose_name="Sửa vai trò")
    can_delete_roles = models.BooleanField(default=False, verbose_name="Xóa vai trò")

    can_view_campus = models.BooleanField(default=False, verbose_name="Xem cơ sở")
    can_add_campus = models.BooleanField(default=False, verbose_name="Thêm cơ sở")
    can_change_campus = models.BooleanField(default=False, verbose_name="Sửa cơ sở")
    can_delete_campus = models.BooleanField(default=False, verbose_name="Xóa cơ sở")

    can_view_building = models.BooleanField(default=False, verbose_name="Xem tòa nhà")
    can_add_building = models.BooleanField(default=False, verbose_name="Thêm tòa nhà")
    can_change_building = models.BooleanField(default=False, verbose_name="Sửa tòa nhà")
    can_delete_building = models.BooleanField(default=False, verbose_name="Xóa tòa nhà")

    can_view_floor = models.BooleanField(default=False, verbose_name="Xem tầng")
    can_add_floor = models.BooleanField(default=False, verbose_name="Thêm tầng")
    can_change_floor = models.BooleanField(default=False, verbose_name="Sửa tầng")
    can_delete_floor = models.BooleanField(default=False, verbose_name="Xóa tầng")

    can_view_room = models.BooleanField(default=False, verbose_name="Xem phòng")
    can_add_room = models.BooleanField(default=False, verbose_name="Thêm phòng")
    can_change_room = models.BooleanField(default=False, verbose_name="Sửa phòng")
    can_delete_room = models.BooleanField(default=False, verbose_name="Xóa phòng")

    can_view_parking = models.BooleanField(default=False, verbose_name="Xem bãi xe")
    can_add_parking = models.BooleanField(default=False, verbose_name="Thêm bãi xe")
    can_change_parking = models.BooleanField(default=False, verbose_name="Sửa bãi xe")
    can_delete_parking = models.BooleanField(default=False, verbose_name="Xóa bãi xe")

    can_view_greenarea = models.BooleanField(default=False, verbose_name="Xem mảng xanh")
    can_add_greenarea = models.BooleanField(default=False, verbose_name="Thêm mảng xanh")
    can_change_greenarea = models.BooleanField(default=False, verbose_name="Sửa mảng xanh")
    can_delete_greenarea = models.BooleanField(default=False, verbose_name="Xóa mảng xanh")

    can_view_tree = models.BooleanField(default=False, verbose_name="Xem cây xanh")
    can_add_tree = models.BooleanField(default=False, verbose_name="Thêm cây xanh")
    can_change_tree = models.BooleanField(default=False, verbose_name="Sửa cây xanh")
    can_delete_tree = models.BooleanField(default=False, verbose_name="Xóa cây xanh")

    can_manage_feedback = models.BooleanField(default=False, verbose_name="Quản lý góp ý / báo lỗi")

    can_view_schedule = models.BooleanField(default=False, verbose_name="Xem thời khóa biểu đã nhập")
    can_import_schedule = models.BooleanField(default=False, verbose_name="Nhập thời khóa biểu từ Excel")
    can_delete_schedule = models.BooleanField(default=False, verbose_name="Xóa đợt nhập thời khóa biểu")

    class Meta:
        verbose_name = "Vai trò"
        verbose_name_plural = "Vai trò"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def has_perm(self, action, resource):
        return bool(getattr(self, f"can_{action}_{resource}", False))


class UserProfile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
        verbose_name="Tài khoản",
    )
    role = models.ForeignKey(
        Role,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
        verbose_name="Vai trò",
    )
    phone = models.CharField(max_length=20, blank=True, verbose_name="Số điện thoại")
    notes = models.TextField(blank=True, verbose_name="Ghi chú")

    class Meta:
        verbose_name = "Hồ sơ người dùng"
        verbose_name_plural = "Hồ sơ người dùng"

    def __str__(self):
        return self.user.get_username()


class PendingEmailRegistration(models.Model):
    """Temporary registration data, removed when the email is verified or expires."""

    email = models.EmailField(db_index=True)
    registration_data = models.JSONField()
    otp_hash = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    last_sent_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    resend_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = "Đăng ký chờ xác minh email"
        verbose_name_plural = "Đăng ký chờ xác minh email"

    def __str__(self):
        return f"{self.email} (chờ xác minh)"


class PasswordResetOTP(models.Model):
    """Short-lived, hashed one-time code for resetting an existing account password."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="password_reset_otps",
        verbose_name="Tài khoản",
    )
    otp_hash = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    last_sent_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    resend_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = "Mã OTP đặt lại mật khẩu"
        verbose_name_plural = "Mã OTP đặt lại mật khẩu"

    def __str__(self):
        return f"OTP đặt lại mật khẩu cho {self.user.get_username()}"


class HomepageFeatureGroup(models.Model):
    title = models.CharField(max_length=220, unique=True, verbose_name="Tiêu đề nhóm tiện ích")
    sort_order = models.PositiveIntegerField(default=0, verbose_name="Thứ tự hiển thị")
    is_active = models.BooleanField(default=True, verbose_name="Đang hiển thị")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Cập nhật lúc")

    class Meta:
        ordering = ("sort_order", "pk")
        verbose_name = "Nhóm tiện ích trang chủ"
        verbose_name_plural = "Nhóm tiện ích trang chủ"

    def __str__(self):
        return self.title


class HomepageBlock(models.Model):
    """Một khối nội dung độc lập có thể thêm, sửa, ẩn hoặc xóa trên trang chủ."""

    class Kind(models.TextChoices):
        HEADER = "header", "Đầu trang"
        HERO = "hero", "Banner chính"
        INTRO = "intro", "Phần giới thiệu"
        FEATURE = "feature", "Thẻ tiện ích"
        FOOTER = "footer", "Chân trang"

    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True, verbose_name="Khu vực")
    eyebrow = models.CharField(max_length=120, blank=True, verbose_name="Nhãn phụ")
    title = models.CharField(max_length=220, verbose_name="Tiêu đề")
    body = models.TextField(blank=True, verbose_name="Nội dung")
    feature_group = models.ForeignKey(
        HomepageFeatureGroup,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="blocks",
        verbose_name="Nhóm tiện ích",
    )
    image = models.ImageField(upload_to="homepage/blocks/", blank=True, verbose_name="Hình ảnh")
    image_alt = models.CharField(max_length=220, blank=True, verbose_name="Mô tả ảnh")
    button_label = models.CharField(max_length=100, blank=True, verbose_name="Nhãn nút")
    button_url = models.CharField(max_length=500, blank=True, verbose_name="Liên kết nút")
    sort_order = models.PositiveIntegerField(default=0, verbose_name="Thứ tự hiển thị")
    is_active = models.BooleanField(default=True, verbose_name="Đang hiển thị")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Cập nhật lúc")

    class Meta:
        ordering = ("kind", "sort_order", "pk")
        verbose_name = "Khối nội dung trang chủ"
        verbose_name_plural = "Các khối nội dung trang chủ"

    def __str__(self):
        return self.title

    @property
    def group_title(self):
        return self.feature_group.title if self.feature_group_id else ""


class FeedbackThread(models.Model):
    class Category(models.TextChoices):
        FEEDBACK = "feedback", "Góp ý"
        BUG = "bug", "Báo lỗi"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="feedback_threads",
        verbose_name="Người gửi",
    )
    username_snapshot = models.CharField(max_length=150, verbose_name="Tên người gửi")
    category = models.CharField(max_length=12, choices=Category.choices, default=Category.FEEDBACK, verbose_name="Loại")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Tạo lúc")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Cập nhật lúc")
    staff_read_at = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name="Nhân viên đã đọc lúc")
    user_read_at = models.DateTimeField(null=True, blank=True, verbose_name="Người gửi đã đọc lúc")

    class Meta:
        ordering = ("-updated_at", "-pk")
        verbose_name = "Hộp thư góp ý / báo lỗi"
        verbose_name_plural = "Hộp thư góp ý / báo lỗi"

    def __str__(self):
        return f"{self.get_category_display()} · {self.username_snapshot}"

    @property
    def unread_for_staff(self):
        return self.staff_read_at is None


class FeedbackMessage(models.Model):
    thread = models.ForeignKey(FeedbackThread, on_delete=models.CASCADE, related_name="messages", verbose_name="Hội thoại")
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="feedback_messages",
        verbose_name="Người gửi tin nhắn",
    )
    sender_name = models.CharField(max_length=150, verbose_name="Tên hiển thị")
    is_staff_reply = models.BooleanField(default=False, verbose_name="Phản hồi của nhân viên")
    reply_to = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replies",
        verbose_name="Trả lời tin nhắn",
    )
    body = models.TextField(blank=True, max_length=3000, verbose_name="Nội dung")
    image = models.ImageField(upload_to="feedback/%Y/%m/", blank=True, verbose_name="Ảnh đính kèm")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Gửi lúc")

    class Meta:
        ordering = ("created_at", "pk")
        verbose_name = "Tin nhắn góp ý / báo lỗi"
        verbose_name_plural = "Tin nhắn góp ý / báo lỗi"

    def __str__(self):
        return f"{self.sender_name} · {self.created_at:%Y-%m-%d %H:%M}"

    @property
    def snippet(self):
        if self.body:
            first_line = self.body.strip().splitlines()[0]
            if len(first_line) > 100:
                return first_line[:97] + "..."
            return first_line
        if self.image:
            return "[Hình ảnh]"
        return ""


class FeedbackReaction(models.Model):
    class Emoji(models.TextChoices):
        LIKE = "👍", "Thích"
        HEART = "❤️", "Yêu thích"
        LAUGH = "😂", "Vui"
        SURPRISED = "😮", "Ngạc nhiên"
        SAD = "😢", "Buồn"
        THANKS = "🙏", "Cảm ơn"

    message = models.ForeignKey(FeedbackMessage, on_delete=models.CASCADE, related_name="reactions", verbose_name="Tin nhắn")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="feedback_reactions", verbose_name="Người thả cảm xúc")
    emoji = models.CharField(max_length=8, choices=Emoji.choices, verbose_name="Emoji")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Thả lúc")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("message", "user", "emoji"), name="unique_feedback_message_reaction"),
        ]
        ordering = ("created_at", "pk")
        verbose_name = "Cảm xúc tin nhắn góp ý"
        verbose_name_plural = "Cảm xúc tin nhắn góp ý"


# ==========================================
# NHÓM 4: THỜI KHÓA BIỂU (IMPORT TỪ EXCEL)
# ==========================================
# THIẾT KẾ CHỐNG XUNG ĐỘT DỮ LIỆU:
#  - ClassSchedule KHÔNG có khóa ngoại tới Room. Lịch học chỉ giữ chuỗi `room_code` độc lập
#    (+ `room_keys` đã chuẩn hóa). Việc "phòng này nằm ở đâu trên bản đồ" được tra cứu
#    động lúc truy vấn (environment: schedule.py -> build_room_index).
#    => Thêm / sửa / xóa Room không bao giờ làm mất hay lỗi lịch học; vẽ lại phòng là tự khớp lại.
#  - ScheduleImport.campus dùng SET_NULL + lưu `campus_name` (ảnh chụp tên) nên xóa cơ sở
#    cũng không làm mất lịch.
#  - Xóa một đợt nhập (ScheduleImport) mới xóa các dòng lịch của chính đợt đó (CASCADE có chủ đích).

class ScheduleImport(models.Model):
    campus = models.ForeignKey(Campus, on_delete=models.SET_NULL, null=True, blank=True, related_name="schedule_imports", verbose_name="Cơ sở")
    campus_name = models.CharField(max_length=255, blank=True, verbose_name="Tên cơ sở (lưu lại)")
    semester_label = models.CharField(max_length=255, blank=True, verbose_name="Học kỳ / Năm học")
    source_filename = models.CharField(max_length=255, verbose_name="Tên file")
    sheet_name = models.CharField(max_length=100, verbose_name="Sheet")
    imported_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="schedule_imports", verbose_name="Người nhập")
    imported_by_name = models.CharField(max_length=150, blank=True, verbose_name="Tên người nhập")
    imported_at = models.DateTimeField(auto_now_add=True, verbose_name="Nhập lúc")
    row_count = models.PositiveIntegerField(default=0, verbose_name="Số dòng lịch")
    skipped_count = models.PositiveIntegerField(default=0, verbose_name="Số dòng bỏ qua")

    class Meta:
        ordering = ("-imported_at", "-id")
        verbose_name = "Đợt nhập thời khóa biểu"
        verbose_name_plural = "Các đợt nhập thời khóa biểu"

    def __str__(self):
        return f"{self.source_filename} · {self.sheet_name} · {self.imported_at:%d/%m/%Y %H:%M}"


class ClassSchedule(models.Model):
    batch = models.ForeignKey(ScheduleImport, on_delete=models.CASCADE, related_name="entries", verbose_name="Đợt nhập")
    class_code = models.CharField(max_length=255, blank=True, verbose_name="Lớp")
    course_code = models.CharField(max_length=50, blank=True, verbose_name="Mã môn học")
    course_name = models.CharField(max_length=255, verbose_name="Môn học")
    lecturer = models.CharField(max_length=255, blank=True, verbose_name="Giảng viên")
    day_of_week = models.PositiveSmallIntegerField(verbose_name="Thứ (2=Thứ hai … 8=Chủ nhật)")
    start_period = models.PositiveSmallIntegerField(verbose_name="Tiết bắt đầu")
    end_period = models.PositiveSmallIntegerField(verbose_name="Tiết kết thúc")
    room_code = models.CharField(max_length=100, blank=True, verbose_name="Mã phòng (gốc từ Excel)")
    room_keys = models.JSONField(default=list, blank=True, verbose_name="Mã phòng chuẩn hóa")
    is_online = models.BooleanField(default=False, verbose_name="Học trực tuyến")
    start_date = models.DateField(verbose_name="Từ ngày")
    end_date = models.DateField(verbose_name="Đến ngày")
    note = models.CharField(max_length=255, blank=True, verbose_name="Ghi chú")
    search_text = models.TextField(blank=True, editable=False)

    class Meta:
        ordering = ("day_of_week", "start_period", "class_code")
        verbose_name = "Lịch học"
        verbose_name_plural = "Lịch học"
        constraints = [
            models.CheckConstraint(condition=models.Q(day_of_week__gte=2, day_of_week__lte=8), name="sched_day_2_8"),
            models.CheckConstraint(condition=models.Q(start_period__gte=1, end_period__lte=12, end_period__gte=models.F("start_period")), name="sched_period_valid"),
            models.CheckConstraint(condition=models.Q(end_date__gte=models.F("start_date")), name="sched_date_valid"),
        ]
        indexes = [
            models.Index(fields=["day_of_week", "start_period"], name="sched_day_period_idx"),
        ]

    @property
    def day_label(self):
        return "Chủ nhật" if self.day_of_week == 8 else f"Thứ {self.day_of_week}"

    @property
    def periods_label(self):
        return f"Tiết {self.start_period}–{self.end_period}"

    def save(self, *args, **kwargs):
        if not self.room_keys and self.room_code:
            from .schedule import expand_room_codes
            keys, online = expand_room_codes(self.room_code)
            self.room_keys = keys
            if online:
                self.is_online = True

        from .schedule import norm_text
        keys_str = " ".join(self.room_keys or [])
        self.search_text = norm_text(" ".join([
            self.class_code or "",
            self.course_code or "",
            self.course_name or "",
            self.lecturer or "",
            self.room_code or "",
            keys_str,
        ]))
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.class_code} · {self.course_name} · {self.day_label} {self.periods_label} · {self.room_code or '—'}"
