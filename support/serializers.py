from rest_framework import serializers

from .models import Conversation, Message

STAFF_NAME = "Jhaytermax Support"


def display_name(user):
    if not user:
        return ""
    full = f"{user.first_name} {user.last_name}".strip()
    return full or user.email or user.username


class MessageSerializer(serializers.ModelSerializer):
    sender_name = serializers.SerializerMethodField()
    has_image = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = ["id", "body", "from_staff", "from_bot", "sender_name", "has_image", "created_at"]

    def get_sender_name(self, obj):
        if obj.from_bot:
            from .bot import BOT_NAME

            return BOT_NAME
        if obj.from_staff:
            first = (obj.sender.first_name if obj.sender else "").strip()
            return f"{first} · {STAFF_NAME}" if first else STAFF_NAME
        return display_name(obj.sender)

    def get_has_image(self, obj):
        return bool(obj.image)


class ConversationSerializer(serializers.ModelSerializer):
    customer_name = serializers.SerializerMethodField()
    customer_email = serializers.SerializerMethodField()
    order_ref = serializers.SerializerMethodField()
    unread = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            "id", "status", "mode", "handoff_reason", "customer_name", "customer_email", "order", "order_ref",
            "last_message_at", "last_message_preview", "unread", "created_at",
        ]

    def get_customer_name(self, obj):
        return display_name(obj.customer)

    def get_customer_email(self, obj):
        return obj.customer.email

    def get_order_ref(self, obj):
        return obj.order.order_id if obj.order_id else None

    def get_unread(self, obj):
        # Annotated in the view; counts messages from the other side since this viewer last looked.
        return getattr(obj, "unread_count", 0)
