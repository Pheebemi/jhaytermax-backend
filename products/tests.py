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


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class GalleryAndSubcategoryTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user("boss", "boss@example.com", "pass12345", role="admin")
        self.client.force_authenticate(self.admin)

    def make_product(self):
        res = self.client.post("/api/products/", {
            "name": "Ofada rice", "price": "9000", "quantity": "5", "image": make_upload("a.png", "PNG", size=(800, 600)),
        }, format="multipart")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["id"]

    def test_extra_photos_slideshow_order_cover_swap_and_cleanup(self):
        pid = self.make_product()
        for color in ((10, 200, 10), (10, 10, 200)):
            res = self.client.post(f"/api/products/{pid}/images/", {"image": make_upload("b.png", "PNG", size=(800, 600), color=color)}, format="multipart")
            self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(res.data["images"]), 2)
        main_before = res.data["image"]
        first_extra = res.data["images"][0]

        res = self.client.post(f"/api/products/{pid}/images/{first_extra['id']}/cover/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["image"], first_extra["image"])  # extra became the main photo
        self.assertIn(main_before, [p["image"] for p in res.data["images"]])  # old main kept as an extra

        res = self.client.delete(f"/api/products/{pid}/images/{res.data['images'][-1]['id']}/")
        self.assertEqual(len(res.data["images"]), 1)

        files = [Product.objects.get(pk=pid).image.path] + [p.image.path for p in Product.objects.get(pk=pid).gallery.all()]
        self.client.delete(f"/api/products/{pid}/")
        self.assertFalse(any(__import__("os").path.exists(f) for f in files))  # all photos removed with the product

    def test_shoppers_cannot_add_photos_and_bad_files_are_refused(self):
        pid = self.make_product()
        res = self.client.post(f"/api/products/{pid}/images/", {"image": SimpleUploadedFile("x.txt", b"hello")}, format="multipart")
        self.assertEqual(res.status_code, 400)
        self.client.force_authenticate(User.objects.create_user("ada", "ada@example.com", "pass12345"))
        res = self.client.post(f"/api/products/{pid}/images/", {"image": make_upload("b.png", "PNG", size=(800, 600))}, format="multipart")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.client.get(f"/api/products/{pid}/").data["images"], [])

    def test_subcategories(self):
        rice = self.client.post("/api/products/categories/", {"name": "Rice"}, format="json").data
        ofada = self.client.post("/api/products/categories/", {"name": "Ofada", "parent_id": rice["id"]}, format="json")
        self.assertEqual(ofada.status_code, 201, ofada.data)
        self.assertEqual(ofada.data["slug"], "rice-ofada")
        beans = self.client.post("/api/products/categories/", {"name": "Beans"}, format="json").data
        # Same sub-category name is fine under a different main category, not twice in the same one.
        self.assertEqual(self.client.post("/api/products/categories/", {"name": "Ofada", "parent_id": beans["id"]}, format="json").status_code, 201)
        self.assertEqual(self.client.post("/api/products/categories/", {"name": "ofada", "parent_id": rice["id"]}, format="json").status_code, 400)
        self.assertEqual(self.client.post("/api/products/categories/", {"name": "rice"}, format="json").status_code, 400)
        # Only one level deep, and a category with sub-categories stays a main category.
        res = self.client.post("/api/products/categories/", {"name": "Deep", "parent_id": ofada.data["id"]}, format="json")
        self.assertEqual(res.status_code, 400)
        res = self.client.patch(f"/api/products/categories/{rice['id']}/", {"parent_id": beans["id"]}, format="json")
        self.assertEqual(res.status_code, 400)

        product = Product.objects.create(name="Ofada 5kg", price=5000, quantity=3, category_id=ofada.data["id"])
        data = self.client.get(f"/api/products/{product.id}/").data
        self.assertEqual(data["category"]["name"], "Ofada")
        self.assertEqual(data["category"]["parent"]["slug"], "rice")
        listing = {c["name"] + str(c["parent_id"]): c for c in self.client.get("/api/products/categories/").data}
        self.assertEqual(listing["RiceNone"]["product_count"], 1)  # counts its sub-categories' products
        self.assertEqual([c["name"] for c in listing["RiceNone"]["children"]], ["Ofada"])
