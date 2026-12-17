import copy

from rest_framework import serializers

from common.validators import require_bilingual_pair

from .models import (
    DeliveryArea,
    DeliverySettings,
    DistanceTier,
    OpeningInterval,
    PeakSurcharge,
)
from .services import delivery_missing, optional_off, pickup_missing


def _coded_names(names):
    return [f"error.missing.{name}" for name in names]


class DeliverySettingsSerializer(serializers.ModelSerializer):
    """The owner's whole delivery configuration, plus what is still missing.

    `missing_for_delivery` / `missing_for_pickup` are the setup checklist:
    plain setting names the admin turns into labels. A branch cannot have
    delivery (or pickup) switched on while its list is not empty.
    """

    missing_for_delivery = serializers.SerializerMethodField()
    missing_for_pickup = serializers.SerializerMethodField()
    optional_off = serializers.SerializerMethodField()

    class Meta:
        model = DeliverySettings
        exclude = ["branch"]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_missing_for_delivery(self, settings):
        return delivery_missing(settings, settings.branch)

    def get_missing_for_pickup(self, settings):
        return pickup_missing(settings, settings.branch)

    def get_optional_off(self, settings):
        return optional_off(settings)

    def validate(self, attrs):
        # Judge the settings as they WOULD be after this save, so that neither
        # switching a thing on nor emptying a required field of something that
        # is already on can slip through.
        candidate = copy.copy(self.instance)
        for name, value in attrs.items():
            setattr(candidate, name, value)
        branch = self.instance.branch

        errors = {}
        if candidate.delivery_enabled:
            missing = delivery_missing(candidate, branch)
            if missing:
                errors["delivery_enabled"] = ["error.deliverySetupIncomplete"]
                errors["missing"] = _coded_names(missing)
        if candidate.pickup_enabled:
            missing = pickup_missing(candidate, branch)
            if missing:
                errors["pickup_enabled"] = ["error.pickupSetupIncomplete"]
                errors.setdefault("missing", [])
                errors["missing"] += [m for m in _coded_names(missing) if m not in errors["missing"]]
        if candidate.min_fee is not None and candidate.max_fee is not None and candidate.min_fee > candidate.max_fee:
            errors["min_fee"] = ["error.feeRangeInvalid"]
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class DeliveryAreaSerializer(serializers.ModelSerializer):
    name_en = serializers.CharField(required=False, allow_blank=True)
    name_ar = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = DeliveryArea
        fields = [
            "id", "name_en", "name_ar", "city", "fee", "min_order_amount",
            "eta_minutes", "max_distance_km", "is_active", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        require_bilingual_pair(attrs, self.instance, "name")
        return attrs


class DistanceTierSerializer(serializers.ModelSerializer):
    class Meta:
        model = DistanceTier
        fields = ["id", "up_to_km", "fee"]
        read_only_fields = ["id"]

    def validate(self, attrs):
        branch = self.context["request"].user.branch
        up_to = attrs.get("up_to_km", self.instance.up_to_km if self.instance else None)
        clash = DistanceTier.objects.filter(settings__branch=branch, up_to_km=up_to)
        if self.instance:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError({"up_to_km": ["error.alreadyExists"]})
        return attrs


class PeakSurchargeSerializer(serializers.ModelSerializer):
    weekdays = serializers.ListField(
        child=serializers.IntegerField(min_value=0, max_value=6), allow_empty=False,
    )

    class Meta:
        model = PeakSurcharge
        fields = ["id", "label", "weekdays", "start_time", "end_time", "amount"]
        read_only_fields = ["id"]

    def validate(self, attrs):
        start = attrs.get("start_time", self.instance.start_time if self.instance else None)
        end = attrs.get("end_time", self.instance.end_time if self.instance else None)
        if start == end:
            raise serializers.ValidationError({"end_time": ["error.hoursInvalid"]})
        if "weekdays" in attrs:
            attrs["weekdays"] = sorted(set(attrs["weekdays"]))
        return attrs


def _minutes(value):
    return value.hour * 60 + value.minute


class OpeningIntervalSerializer(serializers.ModelSerializer):
    class Meta:
        model = OpeningInterval
        fields = ["id", "scope", "weekday", "opens_at", "closes_at"]
        read_only_fields = ["id"]

    def validate(self, attrs):
        get = lambda name: attrs.get(name, getattr(self.instance, name, None) if self.instance else None)  # noqa: E731
        opens, closes, scope, weekday = get("opens_at"), get("closes_at"), get("scope"), get("weekday")
        if opens == closes:
            raise serializers.ValidationError({"closes_at": ["error.hoursInvalid"]})
        if weekday is not None and weekday > 6:
            raise serializers.ValidationError({"weekday": ["error.hoursInvalid"]})

        # Two intervals on the same day may not overlap. An interval that runs
        # past midnight counts as running to the end of its own day here; its
        # spill into the next morning is not compared.
        branch = self.context["request"].user.branch
        start = _minutes(opens)
        end = _minutes(closes) if closes > opens else 24 * 60
        others = OpeningInterval.objects.filter(branch=branch, scope=scope, weekday=weekday)
        if self.instance:
            others = others.exclude(pk=self.instance.pk)
        for other in others:
            other_start = _minutes(other.opens_at)
            other_end = _minutes(other.closes_at) if other.closes_at > other.opens_at else 24 * 60
            if start < other_end and other_start < end:
                raise serializers.ValidationError({"opens_at": ["error.hoursOverlap"]})
        return attrs
