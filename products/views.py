from django.db import transaction
from django.db.models import Max, ProtectedError
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from accounts.permissions import IsAdminOrReadOnly

from .images import ImageProblem, process_product_image
from .models import Category, Product, ProductImage
from .serializers import CategorySerializer, ProductSerializer

MAX_EXTRA_PHOTOS = 8


class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.select_related("category", "category__parent").prefetch_related("gallery")
    serializer_class = ProductSerializer
    permission_classes = [IsAdminOrReadOnly]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    pagination_class = None

    def perform_destroy(self, instance):
        files = [instance.image.name] if instance.image else []
        files += [p.image.name for p in instance.gallery.all()]
        storage = Product._meta.get_field("image").storage
        try:
            instance.delete()
        except ProtectedError:
            raise serializers.ValidationError(
                {"error": "This product is part of existing orders, so it can't be deleted. "
                          "Set its stock to 0 to stop selling it instead."}
            )
        for name in files:
            storage.delete(name)

    # --- Slideshow photos ------------------------------------------------------------

    def _fresh(self, product, code=status.HTTP_200_OK):
        """Reply with the product reloaded, so its photo list reflects the change."""
        product = self.get_queryset().get(pk=product.pk)
        return Response(ProductSerializer(product, context=self.get_serializer_context()).data, status=code)

    @action(detail=True, methods=["post"], url_path="images")
    def add_image(self, request, pk=None):
        """Add one extra photo (multipart field `image`)."""
        product = self.get_object()
        if product.gallery.count() >= MAX_EXTRA_PHOTOS:
            return Response({"image": [f"Up to {MAX_EXTRA_PHOTOS} extra photos per product."]}, status=status.HTTP_400_BAD_REQUEST)
        upload = request.FILES.get("image")
        if not upload:
            return Response({"image": ["Please choose a photo."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            cleaned = process_product_image(upload, product.name)
        except ImageProblem as exc:
            return Response({"image": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
        # No main photo yet? This one becomes it.
        if not product.image:
            product.image.save(cleaned.name, cleaned, save=True)
            return self._fresh(product, status.HTTP_201_CREATED)
        last = product.gallery.aggregate(m=Max("position"))["m"]
        photo = ProductImage(product=product, position=(last or 0) + 1)
        photo.image.save(cleaned.name, cleaned, save=True)
        return self._fresh(product, status.HTTP_201_CREATED)

    @action(detail=True, methods=["delete"], url_path=r"images/(?P<image_id>\d+)")
    def remove_image(self, request, pk=None, image_id=None):
        product = self.get_object()
        photo = get_object_or_404(ProductImage, pk=image_id, product=product)
        name = photo.image.name
        photo.delete()
        photo.image.storage.delete(name)
        return self._fresh(product)

    @action(detail=True, methods=["post"], url_path=r"images/(?P<image_id>\d+)/cover")
    def make_cover(self, request, pk=None, image_id=None):
        """Swap an extra photo with the main photo."""
        product = self.get_object()
        photo = get_object_or_404(ProductImage, pk=image_id, product=product)
        with transaction.atomic():
            old_main = product.image.name if product.image else None
            product.image.name = photo.image.name
            product.save(update_fields=["image", "updated_at"])
            if old_main:
                photo.image.name = old_main
                photo.save(update_fields=["image"])
            else:
                photo.delete()
        return self._fresh(product)


class CategoryViewSet(viewsets.ModelViewSet):
    """All categories, flat. Each has `parent_id` (null for main categories) and
    main categories list their `children` (sub-categories)."""

    queryset = Category.objects.select_related("parent").prefetch_related("children", "children__products", "products")
    serializer_class = CategorySerializer
    permission_classes = [IsAdminOrReadOnly]
    pagination_class = None
