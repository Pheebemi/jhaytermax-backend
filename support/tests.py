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


@override_settings(PRIVATE_MEDIA_ROOT=TMP, STORE_NOTIFY_EMAILS=["shop@example.com"], FRONTEND_URL="https://shop.example.com",
                   CHAT_BOT_ENABLED=False)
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


@override_settings(
    PRIVATE_MEDIA_ROOT=TMP, STORE_NOTIFY_EMAILS=["shop@example.com"], FRONTEND_URL="https://shop.example.com",
    CHAT_BOT_ENABLED=True, CHAT_BOT_SYNC=True, CHAT_BOT_ENGINE="claude",
)
class ChatAssistantTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.ada = User.objects.create_user("ada", "ada@example.com", "pass12345", first_name="Ada", email_verified=True)
        self.agent = User.objects.create_user("kelly", "kelly@example.com", "pass12345", role="admin")
        self.client.force_authenticate(self.ada)

    def start(self, body, answer):
        from unittest import mock

        with mock.patch("support.bot.ask_claude", return_value=answer) as ask, self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(CHATS, {"body": body}, format="multipart")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["conversation"]["id"], ask

    def messages(self, chat_id):
        return self.client.get(f"{CHATS}{chat_id}/messages/").data

    def test_assistant_answers_and_shop_is_not_emailed(self):
        chat_id, ask = self.start("How much is Ofada rice?", {"reply": "Ofada rice is ₦9,000.", "handoff": False, "handoff_reason": ""})
        ask.assert_called_once()
        data = self.messages(chat_id)
        self.assertEqual(data["mode"], "bot")
        reply = data["messages"][-1]
        self.assertTrue(reply["from_bot"])
        self.assertEqual(reply["sender_name"], "Jhaytermax Assistant")
        self.assertEqual(reply["body"], "Ofada rice is ₦9,000.")
        self.assertEqual([m.to for m in mail.outbox], [])  # the assistant handled it
        self.client.force_authenticate(self.agent)
        self.assertEqual(self.client.get(f"{CHATS}unread/").data["unread"], 0)  # nothing for staff yet

    def test_handoff_switches_to_a_person_and_emails_the_shop(self):
        chat_id, _ = self.start(
            "My rice bag arrived torn",
            {"reply": "Sorry! A team member will reply shortly.", "handoff": True, "handoff_reason": "Damaged item"},
        )
        chat = Conversation.objects.get(pk=chat_id)
        self.assertEqual(chat.mode, "human")
        self.assertEqual(chat.handoff_reason, "Damaged item")
        self.assertEqual([m.to for m in mail.outbox], [["shop@example.com"]])
        self.assertIn("needs a person", mail.outbox[0].subject.lower() + mail.outbox[0].body.lower())
        # Once a person has the chat, the assistant stays quiet.
        from unittest import mock

        with mock.patch("support.bot.ask_claude") as ask, self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{CHATS}{chat_id}/messages/", {"body": "Here is a photo"}, format="multipart")
        ask.assert_not_called()
        self.client.force_authenticate(self.agent)
        self.assertEqual(self.client.get(f"{CHATS}unread/").data["unread"], 1)
        self.assertEqual(len(self.client.get(CHATS, {"mode": "human"}).data), 1)

    def test_customer_can_ask_for_a_person_and_staff_can_hand_back(self):
        chat_id, _ = self.start("Hi", {"reply": "Hello! How can I help?", "handoff": False, "handoff_reason": ""})
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"{CHATS}{chat_id}/handoff/")
        self.assertEqual(res.data["mode"], "human")
        self.assertIn("someone will reply", self.messages(chat_id)["messages"][-1]["body"])
        self.assertEqual(len(mail.outbox), 1)

        self.assertEqual(self.client.post(f"{CHATS}{chat_id}/assistant/").status_code, 403)  # customers can't
        self.client.force_authenticate(self.agent)
        self.assertEqual(self.client.post(f"{CHATS}{chat_id}/assistant/").data["mode"], "bot")
        # A staff reply takes the chat over again.
        self.client.post(f"{CHATS}{chat_id}/messages/", {"body": "Hi Ada, Kelly here."}, format="multipart")
        self.assertEqual(Conversation.objects.get(pk=chat_id).mode, "human")

    def test_any_failure_hands_over_to_a_person(self):
        from unittest import mock

        with mock.patch("support.bot.ask_claude", side_effect=RuntimeError("API down")), self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(CHATS, {"body": "Hello?"}, format="multipart")
        chat = Conversation.objects.get(pk=res.data["conversation"]["id"])
        self.assertEqual(chat.mode, "human")
        self.assertIsNone(chat.bot_busy_at)  # not left stuck as "typing"
        self.assertIn("team", chat.messages.last().body)
        self.assertEqual(len(mail.outbox), 1)

    def test_reading_claude_reply_including_fallback_and_refusal(self):
        from types import SimpleNamespace as NS
        from unittest import mock

        from orders.models import Location, State
        from products.models import Product
        from support import bot

        Product.objects.create(name="Ofada rice 5kg", price=9000, quantity=4)
        Location.objects.create(state=State.objects.create(name="Oyo", code="OY"), name="Ogbomosho", delivery_fee=1500, pickup_point="Main motor park")
        chat = Conversation.objects.create(customer=self.ada, mode="bot")
        Message.objects.create(conversation=chat, sender=self.ada, body="Price of ofada?")

        def fake_response(content, stop="end_turn"):
            return NS(stop_reason=stop, content=content)

        with mock.patch("anthropic.Anthropic") as Client:
            create = Client.return_value.beta.messages.create
            create.return_value = fake_response([
                NS(type="text", text='{"reply": "partial'),
                NS(type="fallback"),
                NS(type="text", text='{"reply": "₦9,000 per 5kg bag.", "handoff": false, "handoff_reason": ""}'),
            ])
            answer = bot.ask_claude(chat)
            self.assertEqual(answer, {"reply": "₦9,000 per 5kg bag.", "handoff": False, "handoff_reason": ""})
            kwargs = create.call_args.kwargs
            system = "\n".join(b["text"] for b in kwargs["system"])
            self.assertIn("Ofada rice 5kg | Other | ₦9,000 | 4", system)  # live catalog
            self.assertIn("Ogbomosho, Oyo: ₦1,500, collect at Main motor park", system)
            self.assertIn("You are chatting with Ada", system)
            self.assertEqual(kwargs["messages"], [{"role": "user", "content": "Price of ofada?"}])
            self.assertEqual(kwargs["fallbacks"], "default")

            create.return_value = fake_response([], stop="refusal")
            self.assertTrue(bot.ask_claude(chat)["handoff"])


@override_settings(
    PRIVATE_MEDIA_ROOT=TMP, STORE_NOTIFY_EMAILS=["shop@example.com"], FRONTEND_URL="https://shop.example.com",
    CHAT_BOT_ENABLED=True, CHAT_BOT_SYNC=True, CHAT_BOT_ENGINE="rules",
)
class FreeAssistantTests(APITestCase):
    """The free keyword assistant: answers from shop data, hands tricky things to a person."""

    def setUp(self):
        from orders.models import Location, State
        from payments.models import BankAccount
        from products.models import Category, Product

        cache.clear()
        self.ada = User.objects.create_user("ada", "ada@example.com", "pass12345", first_name="Ada", email_verified=True)
        self.client.force_authenticate(self.ada)
        rice = Category.objects.create(name="Rice")
        Product.objects.create(name="Ofada rice 5kg", price=9000, quantity=20, category=Category.objects.create(name="Ofada", parent=rice))
        Product.objects.create(name="Basmati rice 5kg", price=12000, quantity=0, category=rice)
        Product.objects.create(name="Yam tuber", price=3500, quantity=50)
        Location.objects.create(state=State.objects.create(name="Oyo", code="OY"), name="Ogbomosho", delivery_fee=1500, pickup_point="Main motor park")
        BankAccount.objects.create(bank_name="First Bank", account_number="2049221246", account_name="Jhaytermax Limited")
        self.chat_id = None

    def say(self, text, **files):
        with self.captureOnCommitCallbacks(execute=True):
            if self.chat_id is None:
                res = self.client.post(CHATS, {"body": text, **files}, format="multipart")
                self.chat_id = res.data["conversation"]["id"]
            else:
                self.client.post(f"{CHATS}{self.chat_id}/messages/", {"body": text, **files}, format="multipart")
        chat = Conversation.objects.get(pk=self.chat_id)
        return chat.messages.order_by("-id").first(), chat

    def test_answers_from_shop_data(self):
        reply, chat = self.say("hello")
        self.assertTrue(reply.from_bot)
        self.assertIn("Hello Ada", reply.body)
        self.assertIn("₦9,000", self.say("How much is ofada rice?")[0].body)
        basmati = self.say("do you have basmati")[0].body
        self.assertIn("₦12,000", basmati)
        self.assertIn("sold out", basmati)
        pickup = self.say("do you deliver to Ogbomosho?")[0].body
        self.assertIn("₦1,500", pickup)
        self.assertIn("Main motor park", pickup)
        self.assertIn("doorstep", pickup)
        self.assertIn("2049221246", self.say("what is your account number")[0].body)
        self.assertIn("6-digit code", self.say("how do I order")[0].body)
        self.assertEqual(chat.mode, "bot")
        self.assertEqual(mail.outbox, [])  # nothing for staff

    def test_order_status_only_for_own_orders(self):
        from orders.models import Order

        mine = Order.objects.create(buyer=self.ada, customer_name="Ada", total_amount=10500, status="shipped")
        other = Order.objects.create(customer_name="Eve", total_amount=999, status="pending")
        body = self.say("where is my order")[0].body
        self.assertIn(mine.order_id, body)
        self.assertIn("on the way", body)
        body = self.say(f"status of {other.order_id}")[0].body
        self.assertIn("couldn't find", body)
        self.assertNotIn("999", body)

    def test_hands_over_complaints_photos_and_requests_for_a_person(self):
        reply, chat = self.say("my rice bag arrived torn")
        self.assertTrue(chat.mode == "human" and reply.from_bot)
        self.assertEqual(chat.handoff_reason, "Complaint or refund request.")
        self.assertEqual(len(mail.outbox), 1)

        self.chat_id = None
        reply, chat = self.say("I want to talk to a person")
        self.assertEqual(chat.mode, "human")

        self.chat_id = None
        reply, chat = self.say("see this", image=photo())
        self.assertEqual(chat.mode, "human")

    def test_two_unclear_messages_in_a_row_hand_over(self):
        reply, chat = self.say("blorp zzz")
        self.assertTrue(reply.body.startswith("Sorry, I didn't quite get that."))
        self.assertEqual(chat.mode, "bot")
        reply, chat = self.say("qwerty asdf")
        self.assertEqual(chat.mode, "human")
