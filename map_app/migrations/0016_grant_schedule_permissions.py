from django.db import migrations

ADMIN_NAME = "Quản trị viên"
STAFF_NAME = "Nhân viên CSVC"


def grant(apps, schema_editor):
    Role = apps.get_model("map_app", "Role")
    # Quản trị viên: xem + nhập + xóa TKB. Nhân viên CSVC: chỉ xem. Khách: không có quyền.
    Role.objects.filter(name=ADMIN_NAME).update(
        can_view_schedule=True, can_import_schedule=True, can_delete_schedule=True
    )
    Role.objects.filter(name=STAFF_NAME).update(can_view_schedule=True)


def revoke(apps, schema_editor):
    Role = apps.get_model("map_app", "Role")
    Role.objects.update(can_view_schedule=False, can_import_schedule=False, can_delete_schedule=False)


class Migration(migrations.Migration):
    dependencies = [("map_app", "0015_schedule_and_permissions")]
    operations = [migrations.RunPython(grant, revoke)]
