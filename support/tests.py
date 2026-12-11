import io
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APITestCase

from orders.models import Order
from support.models import Conversation, Message

User = get_user_model()
TMP = tempfile.mkdtemp()
CHATS = "/api/support/conversations/"


def photo(name="damaged.png"):
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 30, 30)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@override_settings(PRIVATE_MEDIA_ROOT=TMP, STORE_NOTIFY_EMAILS=["shop@example.com"], FRONTEND_URL="https://shop.example.com")
class LiveChatTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        cache.clear()
        self.ada = User.objects.create_user("ada", "ada@example.com", "pass12345", first_name="Ada", email_verified=True)
        self.eve = User.objects.create_user("eve", "eve@example.com", "pass12345")
        self.agent = User.objects.create_user("kelly", "kelly@example.com", "pass12345", role="admin", first_name="Kelly")
        self.order = Order.objects.create(buyer=self.ada, customer_name="Ada", total_amount=Decimal("5000"))

    def start(self, **data):
        self.client.force_authenticate(self.ada)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(CHATS, {"body": "My rice bag arrived torn", **data}, format="multipart")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["conversation"]["id"]

    def test_customer_starts_chat_about_order_with_photo_and_shop_is_emailed(self):
        chat_id = self.start(order_id=self.order.id, image=photo())
        chat = Conversation.objects.get(pk=chat_id)
        self.assertEqual(chat.order, self.order)
        message = chat.messages.get()
        self.assertTrue(message.image.name.endswith(".jpg"))  # re-encoded
        self.assertEqual([m.to for m in mail.outbox], [["shop@example.com"]])
        self.assertIn("/blue/chats?open=", mail.outbox[0].body)

        # The photo is only for the customer and staff.
        url = f"/api/support/message-images/{message.id}/"
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_authenticate(self.eve)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_customers_only_see_their_own_chats_and_orders(self):
        chat_id = self.start()
        self.client.force_authenticate(self.eve)
        self.assertEqual(self.client.get(CHATS).data, [])
        self.assertEqual(self.client.get(f"{CHATS}{chat_id}/messages/").status_code, 404)
        res = self.client.post(CHATS, {"body": "hi", "order_id": self.order.id}, format="multipart")
        self.assertEqual(res.status_code, 400)  # not eve's order

    def test_agent_reply_unread_badges_and_polling(self):
        chat_id = self.start()
        self.client.force_authenticate(self.agent)
        self.assertEqual(self.client.get(f"{CHATS}unread/").data["unread"], 1)
        history = self.client.get(f"{CHATS}{chat_id}/messages/").data["messages"]
        self.assertEqual(self.client.get(f"{CHATS}unread/").data["unread"], 0)  # reading clears it

        # Customer looked at the chat long ago, so the reply is emailed to them.
        Conversation.objects.filter(pk=chat_id).update(customer_read_at=timezone.now() - timedelta(hours=1))
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"{CHATS}{chat_id}/messages/", {"body": "Sorry! Please send a photo."}, format="multipart")
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.data["from_staff"])
        self.assertEqual(res.data["sender_name"], "Kelly · Jhaytermax Support")
        self.assertEqual([m.to for m in mail.outbox], [["ada@example.com"]])

        self.client.force_authenticate(self.ada)
        self.assertEqual(self.client.get(f"{CHATS}unread/").data["unread"], 1)
        new = self.client.get(f"{CHATS}{chat_id}/messages/", {"after": history[-1]["id"]}).data["messages"]
        self.assertEqual([m["body"] for m in new], ["Sorry! Please send a photo."])
        self.assertEqual(self.client.get(f"{CHATS}unread/").data["unread"], 0)

    def test_no_email_while_customer_is_in_the_chat(self):
        chat_id = self.start()  # customer just wrote, so they're "active"
        self.client.force_authenticate(self.agent)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{CHATS}{chat_id}/messages/", {"body": "On it"}, format="multipart")
        self.assertEqual(mail.outbox, [])

    def test_closing_and_customer_message_reopens(self):
        chat_id = self.start()
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.client.post(f"{CHATS}{chat_id}/close/").status_code, 403)
        self.client.force_authenticate(self.agent)
        self.assertEqual(self.client.post(f"{CHATS}{chat_id}/close/").data["status"], "closed")
        self.assertEqual(len(self.client.get(CHATS, {"status": "open"}).data), 0)
        self.client.force_authenticate(self.ada)
        self.client.post(f"{CHATS}{chat_id}/messages/", {"body": "Still waiting"}, format="multipart")
        self.assertEqual(Conversation.objects.get(pk=chat_id).status, "open")

    def test_empty_messages_and_bad_files_are_refused(self):
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.client.post(CHATS, {"body": "  "}, format="multipart").status_code, 400)
        self.assertFalse(Conversation.objects.exists())
        pdf = SimpleUploadedFile("x.pdf", b"%PDF-1.4 hello", content_type="application/pdf")
        res = self.client.post(CHATS, {"body": "see file", "image": pdf}, format="multipart")
        self.assertEqual(res.status_code, 400)
        self.assertIn("image", res.data)
        self.assertFalse(Message.objects.exists())

    def test_typing_bubble_shows_for_the_other_side_briefly(self):
        chat_id = self.start()
        url = f"{CHATS}{chat_id}/messages/"
        self.client.force_authenticate(self.agent)
        self.assertFalse(self.client.get(url).data["typing"])
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.client.post(f"{CHATS}{chat_id}/typing/").status_code, 204)
        self.assertFalse(self.client.get(url).data["typing"])  # not shown to yourself
        self.client.force_authenticate(self.agent)
        self.assertTrue(self.client.get(url).data["typing"])
        Conversation.objects.filter(pk=chat_id).update(customer_typing_at=timezone.now() - timedelta(seconds=30))
        self.assertFalse(self.client.get(url).data["typing"])  # stale ping
        self.client.force_authenticate(self.ada)
        self.client.post(f"{CHATS}{chat_id}/typing/")
        self.client.post(url, {"body": "done typing"}, format="multipart")
        self.client.force_authenticate(self.agent)
        self.assertFalse(self.client.get(url).data["typing"])  # sending clears it
