import re
from decimal import Decimal

from rest_framework import serializers

from common.validators import require_bilingual_pair

from .models import Branch

_HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


class BranchSerializer(serializers.ModelSerializer):
    # Neither language is unconditionally required — see require_bilingual_pair
    # in validate(), which only requires whichever one the admin UI has active.
    name_en = serializers.CharField(required=False, allow_blank=True)
    name_ar = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = Branch
        fields = [
            "id", "name_en", "name_ar", "address", "timezone", "currency",
            "logo_url", "favicon_url", "brand_color", "app_banner_url", "support_phone",
            "closed_message_en", "closed_message_ar", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_brand_color(self, value):
        value = (value or "").strip()
        if value and not _HEX_COLOR.match(value):
            raise serializers.ValidationError("error.brandColorInvalid")
        return value

    def validate(self, attrs):
        require_bilingual_pair(attrs, self.instance, "name")
        return attrs


class BranchLocationSerializer(serializers.ModelSerializer):
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=Decimal("-90"), max_value=Decimal("90"))
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=Decimal("-180"), max_value=Decimal("180"))
    geofence_radius_m = serializers.DecimalField(
        max_digits=8, decimal_places=2, min_value=Decimal("0.01"), max_value=Decimal("10000"), required=False,
    )
    attendance_radius_m = serializers.DecimalField(
        max_digits=8, decimal_places=2, min_value=Decimal("1"), max_value=Decimal("10000"), required=False,
    )

    class Meta:
        model = Branch
        fields = ["latitude", "longitude", "geofence_radius_m", "attendance_radius_m"]

    def validate(self, attrs):
        latitude = attrs.get("latitude", self.instance.latitude if self.instance else None)
        longitude = attrs.get("longitude", self.instance.longitude if self.instance else None)
        if (latitude is None) != (longitude is None):
            raise serializers.ValidationError({"location": "error.locationCoordinatesPairRequired"})
        return attrs


class PublicBranchSerializer(serializers.ModelSerializer):
    """
    The handful of branch fields a customer-facing client may see.

    Deliberately narrow: no coordinates, no geofence radius, no attendance
    settings. burger_web needs the restaurant's name and logo to brand itself
    (requirement §17) and nothing else, and this endpoint is AllowAny.
    """

    # What the customer app may do, from the owner's own Delivery settings.
    # Absent settings read as "off / not chosen" (None), never as a built-in
    # value. Nothing here exposes a number, a coordinate or a credential.
    delivery = serializers.SerializerMethodField()

    class Meta:
        model = Branch
        fields = [
            "id", "name_en", "name_ar", "logo_url", "favicon_url", "brand_color", "app_banner_url",
            "support_phone", "closed_message_en", "closed_message_ar", "currency", "delivery",
        ]
        read_only_fields = fields

    def get_delivery(self, branch):
        from delivery.services import public_flags

        return public_flags(branch)
