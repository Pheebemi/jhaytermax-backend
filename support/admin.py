from django.contrib import admin

from .models import Conversation, Message


class MessageInline(admin.TabularInline):
    model = Message
    extra = 0
    fields = ["created_at", "from_staff", "sender", "body", "image"]
    readonly_fields = fields


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    list_display = ["id", "customer", "order", "status", "last_message_at", "last_message_preview"]
    list_filter = ["status"]
    search_fields = ["customer__email", "customer__first_name", "order__order_id"]
    inlines = [MessageInline]
