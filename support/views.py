"""Live chat API.

Customers (signed in) see and write in their own conversations; site admins see all.
There are no websockets on shared hosting, so the site polls `messages/?after=<id>`
every few seconds while a chat is open and `unread/` now and then for the badge.
"""
from django.db import transaction
from django.db.models import Count, F, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from accounts.permissions import is_site_admin
from orders.models import Order

from . import bot, notifications
from .images import ChatImageProblem, clean_chat_image
from .models import Conversation, Message
from .serializers import ConversationSerializer, MessageSerializer

MAX_BODY = 2000
TYPING_SECONDS = 6  # how long a "typing" ping keeps the bubble showing
HISTORY = 300  # newest messages returned when opening a chat


class ChatSendThrottle(UserRateThrottle):
    scope = "chat_send"
    rate = "30/min"


def _unread_filter(staff_view):
    """Messages from the other side newer than this viewer's last look."""
    if staff_view:
        return Q(messages__from_staff=False) & (
            Q(staff_read_at__isnull=True) | Q(messages__created_at__gt=F("staff_read_at"))
        )
    return Q(messages__from_staff=True) & (
        Q(customer_read_at__isnull=True) | Q(messages__created_at__gt=F("customer_read_at"))
    )


class ConversationViewSet(viewsets.ModelViewSet):
    serializer_class = ConversationSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    pagination_class = None
    http_method_names = ["get", "post", "head", "options"]

    def staff_view(self):
        return is_site_admin(self.request.user)

    def get_queryset(self):
        staff = self.staff_view()
        qs = Conversation.objects.select_related("customer", "order")
        if not staff:
            qs = qs.filter(customer=self.request.user)
        else:
            state = self.request.query_params.get("status")
            if state in ("open", "closed"):
                qs = qs.filter(status=state)
            mode = self.request.query_params.get("mode")
            if mode in ("bot", "human"):
                qs = qs.filter(mode=mode)
            q = (self.request.query_params.get("q") or "").strip()
            if q:
                qs = qs.filter(
                    Q(customer__email__icontains=q) | Q(customer__first_name__icontains=q)
                    | Q(customer__last_name__icontains=q) | Q(order__order_id__icontains=q)
                    | Q(last_message_preview__icontains=q)
                )
        return qs.annotate(unread_count=Count("messages", filter=_unread_filter(staff), distinct=True))

    def get_throttles(self):
        if self.action in ("create", "messages") and self.request.method == "POST":
            return [ChatSendThrottle()]
        return super().get_throttles()

    # --- helpers ---------------------------------------------------------------------

    def _post_message(self, conversation, request, first_message=False):
        body = (request.data.get("body") or "").strip()[:MAX_BODY]
        upload = request.FILES.get("image")
        if not body and not upload:
            return None, Response({"detail": "Type a message or attach a photo."}, status=status.HTTP_400_BAD_REQUEST)
        image = None
        if upload:
            try:
                image = clean_chat_image(upload)
            except ChatImageProblem as exc:
                return None, Response({"image": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)

        staff = self.staff_view() and conversation.customer_id != request.user.id
        now = timezone.now()
        was_closed = conversation.status == "closed"
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation, sender=request.user, from_staff=staff, body=body,
            )
            if image:
                message.image.save(image.name, image, save=True)
            conversation.last_message_at = now
            conversation.last_message_preview = (body or "📷 Photo")[:140]
            if staff:
                conversation.staff_read_at = now
                conversation.staff_typing_at = None  # message sent: stop the typing bubble
                conversation.mode = "human"  # a person replying takes over from the assistant
            else:
                conversation.customer_read_at = now
                conversation.customer_typing_at = None
                conversation.status = "open"  # a customer writing again reopens the chat
                if was_closed and bot.enabled():
                    conversation.mode = "bot"  # a resolved chat starts again with the assistant
            conversation.save(update_fields=["last_message_at", "last_message_preview", "staff_read_at",
                                             "customer_read_at", "status", "staff_typing_at", "customer_typing_at",
                                             "mode"])
            if staff:
                notifications.staff_replied(conversation, message)
            elif conversation.mode == "bot":
                bot.schedule(conversation.pk)  # the assistant answers; staff are emailed if it hands over
            else:
                notifications.customer_wrote(conversation, message, first_message)
        return message, None

    # --- endpoints -------------------------------------------------------------------

    def create(self, request, *args, **kwargs):
        """Customer starts a chat (optionally about one of their orders) with a first message."""
        order = None
        order_id = request.data.get("order_id")
        if order_id:
            order = Order.objects.filter(pk=order_id, buyer=request.user).first()
            if not order:
                return Response({"order_id": ["Choose one of your own orders."]}, status=status.HTTP_400_BAD_REQUEST)
        conversation = Conversation.objects.create(
            customer=request.user, order=order, mode="bot" if bot.enabled() else "human"
        )
        message, error = self._post_message(conversation, request, first_message=True)
        if error:
            conversation.delete()
            return error
        conversation = self.get_queryset().get(pk=conversation.pk)
        return Response(
            {"conversation": self.get_serializer(conversation).data, "message": MessageSerializer(message).data},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        """GET: messages (only those after ?after=<id> when polling); marks the chat as read.
        POST: send a message (multipart: body, image)."""
        conversation = self.get_object()
        if request.method == "POST":
            message, error = self._post_message(conversation, request)
            return error or Response(MessageSerializer(message).data, status=status.HTTP_201_CREATED)

        qs = conversation.messages.select_related("sender")
        after = request.query_params.get("after")
        if after and after.isdigit():
            items = list(qs.filter(pk__gt=int(after)))
        else:
            items = list(qs.order_by("-created_at", "-id")[:HISTORY])[::-1]

        # Looking at the chat marks it read for this side.
        as_staff = self.staff_view() and conversation.customer_id != request.user.id
        field = "staff_read_at" if as_staff else "customer_read_at"
        Conversation.objects.filter(pk=conversation.pk).update(**{field: timezone.now()})
        now = timezone.now()
        other_typing_at = conversation.customer_typing_at if as_staff else conversation.staff_typing_at
        typing = bool(other_typing_at and (now - other_typing_at).total_seconds() < TYPING_SECONDS)
        # The assistant writing a reply shows as typing to the customer.
        bot_typing = bool(conversation.bot_busy_at and now - conversation.bot_busy_at < bot.BUSY_TIMEOUT)
        return Response({
            "status": conversation.status,
            "mode": conversation.mode,
            "messages": MessageSerializer(items, many=True).data,
            "typing": typing or (bot_typing and not as_staff),
            "bot_typing": bot_typing,
        })

    @action(detail=True, methods=["post"])
    def handoff(self, request, pk=None):
        """Pass the chat to a person. Customers use it from "Talk to a person"; staff to take over."""
        conversation = self.get_object()
        as_staff = self.staff_view() and conversation.customer_id != request.user.id
        if conversation.mode != "human":
            with transaction.atomic():
                conversation.mode = "human"
                conversation.handoff_reason = "Staff took over." if as_staff else "Customer asked to talk to a person."
                conversation.save(update_fields=["mode", "handoff_reason"])
                if not as_staff:
                    bot._post(
                        conversation,
                        "Of course! I've let our team know, and someone will reply here shortly.",
                        handoff=True,
                        reason=conversation.handoff_reason,
                    )
        return Response(self.get_serializer(self.get_queryset().get(pk=conversation.pk)).data)

    @action(detail=True, methods=["post"])
    def assistant(self, request, pk=None):
        """Staff hand the chat back to the AI assistant."""
        conversation = self.get_object()
        if not self.staff_view():
            return Response({"detail": "Only staff can do this."}, status=status.HTTP_403_FORBIDDEN)
        if not bot.enabled():
            return Response({"detail": "The assistant isn't switched on."}, status=status.HTTP_400_BAD_REQUEST)
        conversation.mode = "bot"
        conversation.save(update_fields=["mode"])
        return Response(self.get_serializer(self.get_queryset().get(pk=conversation.pk)).data)

    @action(detail=True, methods=["post"])
    def typing(self, request, pk=None):
        """'I'm typing' ping (sent every few seconds while typing). Shows a bubble to the other side."""
        conversation = self.get_object()
        as_staff = self.staff_view() and conversation.customer_id != request.user.id
        field = "staff_typing_at" if as_staff else "customer_typing_at"
        Conversation.objects.filter(pk=conversation.pk).update(**{field: timezone.now()})
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        conversation = self.get_object()
        if not self.staff_view():
            return Response({"detail": "Only staff can close a chat."}, status=status.HTTP_403_FORBIDDEN)
        conversation.status = "closed" if request.data.get("open") in (None, False, "false", "0") else "open"
        conversation.save(update_fields=["status"])
        return Response(self.get_serializer(self.get_queryset().get(pk=conversation.pk)).data)

    @action(detail=False, methods=["get"])
    def unread(self, request):
        """Badge count: customers get unread replies; staff get chats waiting for a reply."""
        staff = self.staff_view()
        qs = self.get_queryset().filter(unread_count__gt=0)
        if staff:
            # Chats the assistant is handling don't need staff yet.
            return Response({
                "unread": qs.filter(mode="human").count(),
                "open": Conversation.objects.filter(status="open").count(),
                "assistant_enabled": bot.enabled(),
            })
        return Response({"unread": sum(c.unread_count for c in qs)})


class MessageImageView(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def retrieve(self, request, pk=None):
        message = get_object_or_404(Message.objects.select_related("conversation"), pk=pk)
        if message.conversation.customer_id != request.user.id and not is_site_admin(request.user):
            raise Http404
        if not message.image:
            raise Http404
        response = FileResponse(message.image.open("rb"), content_type="image/jpeg")
        response["Cache-Control"] = "private, max-age=3600"
        response["X-Content-Type-Options"] = "nosniff"
        return response
