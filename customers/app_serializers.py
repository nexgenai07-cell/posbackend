from rest_framework import serializers

from delivery.models import DeliveryArea

from .models import CustomerAccount, CustomerAddress, Language, MarketingConsent
from .services import phone_key


class AccountSerializer(serializers.ModelSerializer):
    phone_verified = serializers.SerializerMethodField()

    class Meta:
        model = CustomerAccount
        fields = ["id", "name", "phone", "language", "phone_verified", "marketing_consent"]
        read_only_fields = fields

    def get_phone_verified(self, account):
        return account.phone_verified_at is not None


class _PhoneField(serializers.CharField):
    def __init__(self, **kwargs):
        super().__init__(max_length=32, **kwargs)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if not phone_key(value):
            raise serializers.ValidationError("error.phoneInvalid")
        return value


# Only an explicit answer is accepted: the app never sends "unknown", and a
# consent box is never pre-ticked on the customer's behalf.
_ANSWERS = [MarketingConsent.OPTED_IN, MarketingConsent.OPTED_OUT]


class RegisterSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    phone = _PhoneField()
    language = serializers.ChoiceField(choices=Language.choices, required=False)
    marketing_consent = serializers.ChoiceField(choices=_ANSWERS, required=False)
    branch = serializers.IntegerField(required=False)


class OtpRequestSerializer(serializers.Serializer):
    phone = _PhoneField()
    branch = serializers.IntegerField(required=False)


class OtpVerifySerializer(serializers.Serializer):
    phone = _PhoneField()
    code = serializers.CharField(max_length=12)
    name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    language = serializers.ChoiceField(choices=Language.choices, required=False)
    marketing_consent = serializers.ChoiceField(choices=_ANSWERS, required=False)
    branch = serializers.IntegerField(required=False)


class ProfileUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, required=False)
    language = serializers.ChoiceField(choices=Language.choices, required=False)
    marketing_consent = serializers.ChoiceField(choices=_ANSWERS, required=False)


class AddressSerializer(serializers.ModelSerializer):
    area = serializers.PrimaryKeyRelatedField(
        queryset=DeliveryArea.objects.filter(is_active=True), required=False, allow_null=True,
    )
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=-90, max_value=90)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=-180, max_value=180)

    class Meta:
        model = CustomerAddress
        fields = [
            "id", "label", "latitude", "longitude", "address_line", "building", "floor",
            "apartment", "notes", "area", "is_default", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
