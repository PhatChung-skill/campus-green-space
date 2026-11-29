import time

from django.core.management.base import BaseCommand

from map_app import environment


class Command(BaseCommand):
    help = "Sinh dữ liệu môi trường giả lập (IoT) và giữ cửa sổ trượt 5 bản ghi/đối tượng."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true", help="Chạy liên tục (tác vụ nền).")
        parser.add_argument("--interval", type=int, default=60, help="Giây giữa 2 lần sinh (mặc định 60).")
        parser.add_argument("--force", action="store_true", help="Bỏ qua chống spam, sinh ngay.")

    def handle(self, *args, **opts):
        while True:
            result = environment.run_tick(force=opts["force"] or opts["loop"])
            self.stdout.write(self.style.SUCCESS(
                f"created={result['created']} deleted={result['deleted']} skipped={result['skipped']} at={result['recorded_at']}"
            ))
            if not opts["loop"]:
                break
            time.sleep(opts["interval"])
