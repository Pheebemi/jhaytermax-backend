from django.contrib.auth import get_user_model
from rest_framework import serializers

User = get_user_model()


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=8)
    name = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=150)

    class Meta:
        model = User
        fields = ["id", "username", "email", "password", "role", "name"]
        # Public sign-up always creates a buyer. Admins are created by an existing
        # admin (Django admin or `createsuperuser`), never self-assigned.
        extra_kwargs = {"email": {"required": True}, "role": {"read_only": True}}

    def create(self, validated_data):
        password = validated_data.pop("password")
        first, _, last = validated_data.pop("name", "").strip().partition(" ")
        validated_data["first_name"], validated_data["last_name"] = first[:150], last.strip()[:150]
        validated_data["role"] = User.Roles.BUYER
        user = User(**validated_data)
        user.set_password(password)
        user.save()
        return user


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "username", "email", "first_name", "last_name", "role", "is_staff", "is_superuser", "email_verified"]
        read_only_fields = fields

