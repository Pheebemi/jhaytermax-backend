from django.db.models import ProtectedError
from rest_framework import serializers, viewsets

from accounts.permissions import IsAdminOrReadOnly

from .models import Category, Product
from .serializers import CategorySerializer, ProductSerializer


class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.select_related("category").all()
    serializer_class = ProductSerializer
    permission_classes = [IsAdminOrReadOnly]
    pagination_class = None

    def perform_destroy(self, instance):
        image_name = instance.image.name if instance.image else None
        try:
            instance.delete()
            if image_name:
                instance.image.storage.delete(image_name)
        except ProtectedError:
            raise serializers.ValidationError(
                {"error": "This product is part of existing orders, so it can't be deleted. "
                          "Set its stock to 0 to stop selling it instead."}
            )


class CategoryViewSet(viewsets.ModelViewSet):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    permission_classes = [IsAdminOrReadOnly]
    pagination_class = None
