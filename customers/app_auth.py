"""
Tokens and authentication for the customer mobile app.

These are a different token TYPE from the staff tokens (`customer_access` /
`customer_refresh` against `access` / `refresh`), so a customer token is
rejected by StaffJWTAuthentication and a staff token is rejected here, even
though both are signed with the same key.
"""

from django.conf import settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from .models import CustomerAccount

ACCOUNT_CLAIM = "account_id"


class CustomerAccessToken(AccessToken):
    token_type = "customer_access"
    lifetime = settings.CUSTOMER_JWT["ACCESS_LIFETIME"]


class CustomerRefreshToken(RefreshToken):
    token_type = "customer_refresh"
    lifetime = settings.CUSTOMER_JWT["REFRESH_LIFETIME"]
    access_token_class = CustomerAccessToken


def _live_account(account_id):
    return CustomerAccount.objects.filter(pk=account_id, deleted_at__isnull=True).first()


def issue_tokens(account):
    refresh = CustomerRefreshToken()
    refresh[ACCOUNT_CLAIM] = account.pk
    return {"access": str(refresh.access_token), "refresh": str(refresh)}


def refresh_tokens(raw_refresh):
    """A new access + refresh pair for a valid refresh token, else 401."""
    if not raw_refresh or not isinstance(raw_refresh, str):
        raise AuthenticationFailed()  # (a missing token must not mint a fresh, empty one)
    try:
        refresh = CustomerRefreshToken(raw_refresh)
    except TokenError:
        raise AuthenticationFailed()
    account = _live_account(refresh.get(ACCOUNT_CLAIM))
    if account is None:
        raise AuthenticationFailed()
    return account, issue_tokens(account)


class CustomerJWTAuthentication(JWTAuthentication):
    def get_validated_token(self, raw_token):
        try:
            return CustomerAccessToken(raw_token)
        except TokenError as exc:
            raise InvalidToken(str(exc))

    def get_user(self, validated_token):
        account = _live_account(validated_token.get(ACCOUNT_CLAIM))
        if account is None:
            raise InvalidToken("Account not found or deleted")
        return account


class IsCustomerAccount(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, CustomerAccount)
