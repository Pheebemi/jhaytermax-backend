from rest_framework import serializers

from .images import ImageProblem, process_product_image
from .models import Category, Product


class CategorySerializer(serializers.ModelSerializer):
    product_count = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = ["id", "name", "slug", "product_count"]
        read_only_fields = ["slug"]

    def get_product_count(self, obj):
        return obj.products.count()


class _ProductValidation:
    def validate_price(self, value):
        if value <= 0:
            raise serializers.ValidationError("Price must be more than zero.")
        return value


class ProductSerializer(_ProductValidation, serializers.ModelSerializer):
    category = CategorySerializer(read_only=True)
    category_id = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.all(), source="category", write_only=True, required=False, allow_null=True
    )
    # A plain FileField so our own processor (not DRF's stricter check) decides what's
    # usable and gives a friendly reason when it isn't. Output is still the image URL.
    image = serializers.FileField(required=False, allow_null=True)

    def validate_image(self, value):
        if not value:
            return value
        try:
            return process_product_image(value, self.initial_data.get("name", ""))
        except ImageProblem as exc:
            raise serializers.ValidationError(str(exc))

    def update(self, instance, validated_data):
        old = instance.image if "image" in validated_data else None
        old_name = old.name if old else None
        product = super().update(instance, validated_data)
        # Remove the replaced photo so old uploads don't pile up in media/.
        if old_name and old_name != (product.image.name if product.image else None):
            product.image.storage.delete(old_name)
        return product

    class Meta:
        model = Product
        fields = [
            "id",
            "name",
            "description",
            "price",
            "category",
            "category_id",
            "quantity",
            "image",
            "created_at",
            "updated_at",
        ]

