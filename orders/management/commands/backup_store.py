"""Back up the shop: all data (as JSON) plus uploaded photos and receipts, in one zip.

    python manage.py backup_store            # writes to BACKUP_DIR, keeps the newest 14
    python manage.py backup_store --keep 30

Run daily from cron and copy the zips somewhere off the server now and then.
The zip contains customer details: keep it private.
Restore data with:  python manage.py loaddata <data.json from the zip>
"""
import io
import zipfile
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = "Zip the database (as JSON) and uploaded files into BACKUP_DIR."

    def add_arguments(self, parser):
        parser.add_argument("--keep", type=int, default=14, help="How many backups to keep")

    def handle(self, *args, keep=14, **options):
        backup_dir = Path(settings.BACKUP_DIR)
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S")
        target = backup_dir / f"jhaytermax-backup-{stamp}.zip"

        data = io.StringIO()
        call_command(
            "dumpdata",
            "--natural-foreign",
            "--natural-primary",
            "--exclude=contenttypes",
            "--exclude=auth.permission",
            "--exclude=sessions",
            "--exclude=admin.logentry",
            "--indent=1",
            stdout=data,
        )

        files = 0
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("data.json", data.getvalue())
            for label, root in (("media", settings.MEDIA_ROOT), ("private_media", settings.PRIVATE_MEDIA_ROOT)):
                root = Path(root)
                if not root.exists():
                    continue
                for path in root.rglob("*"):
                    if path.is_file():
                        zf.write(path, f"{label}/{path.relative_to(root).as_posix()}")
                        files += 1

        old = sorted(backup_dir.glob("jhaytermax-backup-*.zip"))[:-keep] if keep > 0 else []
        for path in old:
            path.unlink(missing_ok=True)

        size_kb = target.stat().st_size // 1024
        self.stdout.write(self.style.SUCCESS(
            f"Backup written: {target} ({size_kb} KB, {files} files). Removed {len(old)} old backup(s)."
        ))
