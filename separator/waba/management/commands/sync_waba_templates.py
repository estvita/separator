from django.core.management.base import BaseCommand

from separator.waba.models import Waba
from separator.waba.utils import save_approved_templates


class Command(BaseCommand):
    help = "Load the templates of every WABA from Meta in this process (not through Celery)."

    def handle(self, *args, **options):
        failed = 0
        wabas = Waba.objects.select_related("app__fallback_app").order_by("id")
        for waba in wabas:
            try:
                count = save_approved_templates(waba.id)
            except Exception as exc:
                failed += 1
                self.stderr.write(f"{waba.waba_id}: {exc}")
            else:
                self.stdout.write(f"{waba.waba_id}: {count}")
        self.stdout.write(f"ok: {len(wabas) - failed}, failed: {failed}")
