from django.db import models


class StaffDeviceToken(models.Model):
    """A staff member's phone (the staff app). Separate from customer phones so
    neither kind of login can ever register for the other's notifications."""

    staff = models.ForeignKey("accounts.Staff", on_delete=models.CASCADE, related_name="devices")
    token = models.CharField(max_length=255, unique=True)
    platform = models.CharField(max_length=10, blank=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]


class DeviceToken(models.Model):
    """A phone that can be sent push notifications for one customer account.
    The token is the Expo push token the app registers after its first
    checkout; it is removed when the account is deleted, when the customer
    turns notifications off, or when Expo says the device is gone."""

    account = models.ForeignKey("customers.CustomerAccount", on_delete=models.CASCADE, related_name="devices")
    token = models.CharField(max_length=255, unique=True)
    platform = models.CharField(max_length=10, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]
