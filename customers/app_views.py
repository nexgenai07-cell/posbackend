"""
The customer mobile app's account endpoints, mounted at /api/app/
(docs/mobile-app-plan.md §6.1, §6.9).

There is no sign-up screen. With `verification_mode = none` the app calls
`register` by itself at the first checkout, from the name and phone the
customer typed. With verification on, the same moment goes through
`otp/request` + `otp/verify` instead.
"""

from django.db import transaction
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.exceptions import APIException, NotFound
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from common.throttling import FailClosedScopedRateThrottle
from delivery.models import DeliverySettings, VerificationMode
from delivery.services import resolve_public_branch

from .app_auth import CustomerJWTAuthentication, IsCustomerAccount, issue_tokens, refresh_tokens
from .app_serializers import (
    AccountSerializer,
    AddressSerializer,
    OtpRequestSerializer,
    OtpVerifySerializer,
    ProfileUpdateSerializer,
    RegisterSerializer,
)
from .models import CustomerAccount
from .otp import OtpError, OtpNotConfigured, send_code, verify_code
from .services import delete_account, phone_key


class NotConfigured(APIException):
    """503 with the project's {"error": code} body: the owner has not finished
    a setting this endpoint depends on, so it refuses instead of guessing."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    def __init__(self, code):
        super().__init__(code)


def _branch(raw):
    branch = resolve_public_branch(raw)
    if branch is None:
        raise NotFound()
    return branch


def _mode(branch):
    settings = DeliverySettings.objects.filter(branch=branch).first()
    mode = settings.verification_mode if settings else ""
    if not mode:
        raise NotConfigured("error.verificationNotConfigured")
    return mode


def _client_ip(request):
    return request.META.get("REMOTE_ADDR") or None


def _apply_consent(account, answer):
    if answer and answer != account.marketing_consent:
        account.marketing_consent = answer
        account.consent_changed_at = timezone.now()


def _session(account, http_status=status.HTTP_200_OK):
    return Response({"account": AccountSerializer(account).data, **issue_tokens(account)}, status=http_status)


class RegisterView(APIView):
    """
    POST {name, phone, [language], [marketing_consent], [branch]}.

    Only when the branch's verification_mode is `none`: the phone is not
    proven, so the account is created unverified and never matched to anyone
    else's by that number. With verification on this answers 409
    error.verificationRequired and the app uses the OTP endpoints.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [FailClosedScopedRateThrottle]
    throttle_scope = "app-register"

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if _mode(_branch(data.get("branch"))) != VerificationMode.NONE:
            return Response({"error": "error.verificationRequired"}, status=status.HTTP_409_CONFLICT)

        account = CustomerAccount(
            name=data["name"].strip(), phone=data["phone"].strip(), phone_key=phone_key(data["phone"]),
            language=data.get("language", ""), last_login_at=timezone.now(),
        )
        _apply_consent(account, data.get("marketing_consent"))
        account.save()
        return _session(account, status.HTTP_201_CREATED)


class OtpRequestView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [FailClosedScopedRateThrottle]
    throttle_scope = "app-otp-request"

    def post(self, request):
        serializer = OtpRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        mode = _mode(_branch(data.get("branch")))
        if mode == VerificationMode.NONE:
            return Response({"error": "error.verificationNotEnabled"}, status=status.HTTP_409_CONFLICT)
        try:
            send_code(mode, data["phone"], ip=_client_ip(request))
        except OtpNotConfigured:
            raise NotConfigured("error.otpNotConfigured")
        except OtpError as exc:
            return Response({"error": exc.code}, status=exc.status_code)
        return Response(status=status.HTTP_204_NO_CONTENT)


class OtpVerifyView(APIView):
    """
    POST {phone, code, [name], [language], [marketing_consent], [branch]}.

    A phone that is already verified on another account signs that account in
    (this is how history is recovered on a new phone). Otherwise, if the
    request carries the token of an unverified account, that account becomes
    the verified one; failing that a new verified account is created.
    """

    permission_classes = [AllowAny]
    authentication_classes = [CustomerJWTAuthentication]
    throttle_classes = [FailClosedScopedRateThrottle]
    throttle_scope = "app-otp-verify"

    def post(self, request):
        serializer = OtpVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        mode = _mode(_branch(data.get("branch")))
        if mode == VerificationMode.NONE:
            return Response({"error": "error.verificationNotEnabled"}, status=status.HTTP_409_CONFLICT)
        try:
            verify_code(mode, data["phone"], data["code"])
        except OtpNotConfigured:
            raise NotConfigured("error.otpNotConfigured")
        except OtpError as exc:
            return Response({"error": exc.code}, status=exc.status_code)

        key = phone_key(data["phone"])
        now = timezone.now()
        with transaction.atomic():
            account = (CustomerAccount.objects.select_for_update()
                       .filter(phone_key=key, phone_verified_at__isnull=False).first())
            created = False
            if account is None:
                if isinstance(request.user, CustomerAccount):
                    account = CustomerAccount.objects.select_for_update().get(pk=request.user.pk)
                else:
                    account, created = CustomerAccount(), True
                account.phone = data["phone"].strip()
                account.phone_key = key
                account.phone_verified_at = now
                if data.get("name"):
                    account.name = data["name"].strip()
                if data.get("language"):
                    account.language = data["language"]
            _apply_consent(account, data.get("marketing_consent"))
            account.last_login_at = now
            account.save()
        return _session(account, status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class RefreshView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [FailClosedScopedRateThrottle]
    throttle_scope = "app-refresh"

    def post(self, request):
        _account, tokens = refresh_tokens(request.data.get("refresh"))
        return Response(tokens)


class _AccountAPIView(APIView):
    authentication_classes = [CustomerJWTAuthentication]
    permission_classes = [IsCustomerAccount]


class MeView(_AccountAPIView):
    """GET the profile, PATCH name/language/marketing choice, DELETE the account."""

    def get(self, request):
        return Response(AccountSerializer(request.user).data)

    def patch(self, request):
        serializer = ProfileUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        account = request.user
        for field in ("name", "language"):
            if field in data:
                setattr(account, field, data[field])
        _apply_consent(account, data.get("marketing_consent"))
        account.save()
        return Response(AccountSerializer(account).data)

    def delete(self, request):
        delete_account(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AddressViewSet(viewsets.ModelViewSet):
    """The signed-in customer's own address book; never anyone else's."""

    authentication_classes = [CustomerJWTAuthentication]
    permission_classes = [IsCustomerAccount]
    serializer_class = AddressSerializer
    pagination_class = None

    def get_queryset(self):
        return self.request.user.addresses.all()

    def _single_default(self, address):
        if address.is_default:
            self.request.user.addresses.exclude(pk=address.pk).filter(is_default=True).update(is_default=False)

    @transaction.atomic
    def perform_create(self, serializer):
        self._single_default(serializer.save(account=self.request.user))

    @transaction.atomic
    def perform_update(self, serializer):
        self._single_default(serializer.save())
