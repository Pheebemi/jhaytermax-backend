from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import ConversationViewSet, MessageImageView

router = DefaultRouter()
router.register(r"conversations", ConversationViewSet, basename="conversation")
router.register(r"message-images", MessageImageView, basename="message-image")

urlpatterns = [path("", include(router.urls))]
