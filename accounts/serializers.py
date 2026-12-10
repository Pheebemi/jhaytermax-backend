from django.contrib.auth import get_user_model
from rest_framework import serializers

User = get_user_model()


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=8)

    class Meta:
        model = User
        fields = ["id", "username", "email", "password", "role"]
        # Public sign-up always creates a buyer. Admins are created by an existing
        # admin (Django admin or `createsuperuser`), never self-assigned.
        extra_kwargs = {"email": {"required": True}, "role": {"read_only": True}}

    def create(self, validated_data):
        password = validated_data.pop("password")
        validated_data["role"] = User.Roles.BUYER
        user = User(**validated_data)
        user.set_password(password)
        user.save()
        return user


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "username", "email", "role", "is_staff", "is_superuser"]

