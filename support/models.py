"""Live chat between customers and the shop's staff."""
from django.conf import settings
from django.db import models

from payments.storage import private_storage


class Conversation(models.Model):
    STATUS_CHOICES = [("open", "Open"), ("closed", "Closed")]
    # Who answers: the AI assistant first, then a person once it hands over (or staff take over).
    MODE_CHOICES = [("bot", "Assistant"), ("human", "Person")]

    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="conversations")
    # Optional: the order a complaint or question is about.
    order = models.ForeignKey("orders.Order", on_delete=models.SET_NULL, null=True, blank=True, related_name="conversations")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="open")
    mode = models.CharField(max_length=10, choices=MODE_CHOICES, default="human")
    # Why the assistant passed the chat to a person (shown to staff).
    handoff_reason = models.CharField(max_length=255, blank=True)
    # Set while the assistant is writing a reply (shows the typing bubble, stops two replies at once).
    bot_busy_at = models.DateTimeField(null=True, blank=True)
    last_message_at = models.DateTimeField(auto_now_add=True, db_index=True)
    last_message_preview = models.CharField(max_length=140, blank=True)
    # When each side last looked at the chat; messages after this are "unread" for them.
    customer_read_at = models.DateTimeField(null=True, blank=True)
    staff_read_at = models.DateTimeField(null=True, blank=True)
    # Last time each side was typing; shown as a "typing…" bubble to the other side for a few seconds.
    customer_typing_at = models.DateTimeField(null=True, blank=True)
    staff_typing_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-last_message_at"]

    def __str__(self):
        return f"Chat #{self.pk} with {self.customer}"


class Message(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    from_staff = models.BooleanField(default=False)
    # Written by the AI assistant (from_staff is also True, so it counts as the shop's side).
    from_bot = models.BooleanField(default=False)
    body = models.TextField(blank=True)
    # Photos (e.g. of a damaged item) are private: served only through an authenticated endpoint.
    image = models.FileField(upload_to="chat/%Y/%m/", storage=private_storage, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"Message #{self.pk} in chat #{self.conversation_id}"
