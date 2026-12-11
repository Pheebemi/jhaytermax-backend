import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage


class PrivateStorage(FileSystemStorage):
    """Files kept outside MEDIA_ROOT, so the web server never serves them directly.

    Bank-transfer receipts live here; admins view them through
    GET /api/payments/payments/<id>/proof/, which checks permissions.
    The folder is read from settings.PRIVATE_MEDIA_ROOT on every use, so changing
    the setting (on the server, or in tests) takes effect.
    """

    @property
    def base_location(self):
        return settings.PRIVATE_MEDIA_ROOT

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    def url(self, name):
        raise ValueError("Private files have no public URL; use the authenticated proof endpoint.")


def private_storage():
    return PrivateStorage()
