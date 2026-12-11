from rest_framework import serializers

from .images import ImageProblem, process_product_image
from .models import Category, Product, ProductImage


class SubCategorySerializer(serializers.ModelSerializer):
    product_count = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = ["id", "name", "slug", "product_count"]

    def get_product_count(self, obj):
        return obj.products.count()


class CategorySerializer(serializers.ModelSerializer):
    """Main categories list their sub-categories; product_count includes those too."""

    parent_id = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.all(), source="parent", required=False, allow_null=True
    )
    parent_name = serializers.SerializerMethodField()
    children = SubCategorySerializer(many=True, read_only=True)
    product_count = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = ["id", "name", "slug", "parent_id", "parent_name", "children", "product_count"]
        read_only_fields = ["slug"]

    def get_parent_name(self, obj):
        return obj.parent.name if obj.parent_id else None

    def get_product_count(self, obj):
        own = obj.products.count()
        return own + sum(c.products.count() for c in obj.children.all()) if not obj.parent_id else own

    def validate(self, attrs):
        instance = self.instance
        parent = attrs.get("parent", instance.parent if instance else None)
        name = (attrs.get("name") or (instance.name if instance else "")).strip()
        if "name" in attrs:
            attrs["name"] = name
        if parent is not None:
            if instance and parent.pk == instance.pk:
                raise serializers.ValidationError({"parent_id": "A category can't be inside itself."})
            if parent.parent_id:
                raise serializers.ValidationError({"parent_id": "Sub-categories go one level deep: pick a main category."})
            if instance and instance.children.exists():
                raise serializers.ValidationError({"parent_id": f"{instance.name} has its own sub-categories, so it must stay a main category."})
        clash = Category.objects.filter(parent=parent, name__iexact=name)
        if instance:
            clash = clash.exclude(pk=instance.pk)
        if name and clash.exists():
            where = f" in {parent.name}" if parent else ""
            raise serializers.ValidationError({"name": f"There's already a category called {name}{where}."})
        return attrs


class ProductCategorySerializer(serializers.ModelSerializer):
    """The product's category, with its main category when it's a sub-category."""

    parent = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = ["id", "name", "slug", "parent"]

    def get_parent(self, obj):
        p = obj.parent
        return {"id": p.id, "name": p.name, "slug": p.slug} if p else None


class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ["id", "image", "position"]


class _ProductValidation:
    def validate_price(self, value):
        if value <= 0:
            raise serializers.ValidationError("Price must be more than zero.")
        return value


class ProductSerializer(_ProductValidation, serializers.ModelSerializer):
    category = ProductCategorySerializer(read_only=True)
    # Extra slideshow photos after the main `image`.
    images = ProductImageSerializer(source="gallery", many=True, read_only=True)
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
            "images",
            "created_at",
            "updated_at",
        ]

