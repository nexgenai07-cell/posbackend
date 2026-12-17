from django.contrib import admin

from .models import DeliveryArea, DeliverySettings, DistanceTier, OpeningInterval, PeakSurcharge


class TierInline(admin.TabularInline):
    model = DistanceTier
    extra = 0


class SurchargeInline(admin.TabularInline):
    model = PeakSurcharge
    extra = 0


@admin.register(DeliverySettings)
class DeliverySettingsAdmin(admin.ModelAdmin):
    list_display = ("branch", "delivery_enabled", "pickup_enabled", "paused", "coverage_mode", "fee_mode")
    inlines = [TierInline, SurchargeInline]


@admin.register(DeliveryArea)
class DeliveryAreaAdmin(admin.ModelAdmin):
    list_display = ("name_en", "name_ar", "city", "branch", "fee", "is_active")


@admin.register(OpeningInterval)
class OpeningIntervalAdmin(admin.ModelAdmin):
    list_display = ("branch", "scope", "weekday", "opens_at", "closes_at")
