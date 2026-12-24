from django.core.management.base import BaseCommand
from django.db import connection, transaction

OLD_LABEL = "freepbx"
NEW_LABEL = "voip"
TABLES = ("server", "extension")


class Command(BaseCommand):
    help = "Rename the voip app label from freepbx to voip in the database. Run before migrate."

    def handle(self, *args, **options):
        existing = set(connection.introspection.table_names())
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("UPDATE django_migrations SET app = %s WHERE app = %s", [NEW_LABEL, OLD_LABEL])
            migrations = cursor.rowcount
            cursor.execute(
                "UPDATE django_content_type SET app_label = %s WHERE app_label = %s", [NEW_LABEL, OLD_LABEL]
            )
            content_types = cursor.rowcount
            renamed = []
            for model in TABLES:
                old_table, new_table = f"{OLD_LABEL}_{model}", f"{NEW_LABEL}_{model}"
                if old_table in existing and new_table not in existing:
                    cursor.execute(
                        f"ALTER TABLE {connection.ops.quote_name(old_table)} "
                        f"RENAME TO {connection.ops.quote_name(new_table)}"
                    )
                    renamed.append(new_table)
        self.stdout.write(
            f"migrations: {migrations}, content types: {content_types}, tables: {', '.join(renamed) or '-'}"
        )
