import io
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image
from rest_framework.test import APITestCase

from products.models import Category, Product

User = get_user_model()
TEMP_MEDIA = tempfile.mkdtemp()


def make_upload(name, fmt, size=(3000, 2000), mode="RGB", color=(200, 30, 30), exif_orientation=None):
    image = Image.new(mode, size, color)
    buf = io.BytesIO()
    kwargs = {}
    if exif_orientation:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation  # Orientation tag
        kwargs["exif"] = exif
    image.save(buf, format=fmt, **kwargs)
    return SimpleUploadedFile(name, buf.getvalue(), content_type=f"image/{fmt.lower()}")


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class ProductImageTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.admin = User.objects.create_user("boss", "boss@example.com", "pass12345", role="admin")
        self.client.force_authenticate(self.admin)
        self.category = Category.objects.create(name="Grains")

    def upload(self, file, **extra):
        data = {"name": "Ofada Rice 50kg", "price": "45000", "quantity": "10", "category_id": self.category.id, "image": file}
        data.update(extra)
        return self.client.post("/api/products/", data, format="multipart")

    def stored_image(self, product_id):
        product = Product.objects.get(id=product_id)
        product.image.open()
        return product, Image.open(product.image)

    def test_large_photo_is_resized_to_jpeg(self):
        res = self.upload(make_upload("big.jpg", "JPEG", size=(4000, 3000)))
        self.assertEqual(res.status_code, 201, res.data)
        product, img = self.stored_image(res.data["id"])
        self.assertEqual(img.format, "JPEG")
        self.assertEqual(max(img.size), 1600)
        self.assertTrue(product.image.name.startswith("products/ofada-rice-50kg-"))
        self.assertTrue(res.data["image"].startswith("http"))  # absolute URL for the frontend

    def test_transparent_png_gets_white_background(self):
        res = self.upload(make_upload("logo.png", "PNG", size=(800, 800), mode="RGBA", color=(0, 0, 0, 0)))
        self.assertEqual(res.status_code, 201, res.data)
        _, img = self.stored_image(res.data["id"])
        self.assertEqual(img.mode, "RGB")
        self.assertEqual(img.getpixel((10, 10)), (255, 255, 255))

    def test_webp_and_gif_are_converted(self):
        for name, fmt in (("a.webp", "WEBP"), ("b.gif", "GIF")):
            res = self.upload(make_upload(name, fmt, size=(600, 600)))
            self.assertEqual(res.status_code, 201, (name, res.data))
            _, img = self.stored_image(res.data["id"])
            self.assertEqual(img.format, "JPEG")

    def test_sideways_phone_photo_is_rotated_upright(self):
        # Stored landscape 3000x2000 but EXIF says "rotate 90°": should end up portrait.
        res = self.upload(make_upload("phone.jpg", "JPEG", size=(3000, 2000), exif_orientation=6))
        self.assertEqual(res.status_code, 201, res.data)
        _, img = self.stored_image(res.data["id"])
        self.assertGreater(img.height, img.width)

    def test_non_image_is_rejected_with_friendly_message(self):
        bad = SimpleUploadedFile("notes.pdf", b"%PDF-1.4 not an image", content_type="application/pdf")
        res = self.upload(bad)
        self.assertEqual(res.status_code, 400)
        self.assertIn("JPG, PNG or WebP", str(res.data["image"]))

    def test_tiny_image_is_rejected(self):
        res = self.upload(make_upload("tiny.png", "PNG", size=(80, 80)))
        self.assertEqual(res.status_code, 400)
        self.assertIn("blurry", str(res.data["image"]))

    def test_replacing_and_deleting_cleans_up_files(self):
        res = self.upload(make_upload("one.jpg", "JPEG", size=(800, 800)))
        product = Product.objects.get(id=res.data["id"])
        first = product.image.name
        storage = product.image.storage

        res = self.client.patch(
            f"/api/products/{product.id}/", {"image": make_upload("two.jpg", "JPEG", size=(800, 800))}, format="multipart"
        )
        self.assertEqual(res.status_code, 200, res.data)
        product.refresh_from_db()
        self.assertFalse(storage.exists(first))
        self.assertTrue(storage.exists(product.image.name))

        second = product.image.name
        self.assertEqual(self.client.delete(f"/api/products/{product.id}/").status_code, 204)
        self.assertFalse(storage.exists(second))

    def test_editing_without_new_photo_keeps_existing(self):
        res = self.upload(make_upload("one.jpg", "JPEG", size=(800, 800)))
        before = Product.objects.get(id=res.data["id"]).image.name
        res = self.client.put(
            f"/api/products/{res.data['id']}/",
            {"name": "Renamed", "price": "50000", "quantity": "3"},
            format="multipart",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(Product.objects.get(id=res.data["id"]).image.name, before)

    def test_buyers_cannot_upload(self):
        self.client.force_authenticate(User.objects.create_user("ada", "ada@example.com", "pass12345"))
        res = self.upload(make_upload("x.jpg", "JPEG", size=(800, 800)))
        self.assertEqual(res.status_code, 403)
