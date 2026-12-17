from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from customers.app_auth import CustomerJWTAuthentication, IsCustomerAccount

from .models import DeviceToken


class DeviceView(APIView):
    """POST {token, [platform]} registers this phone; DELETE {token} removes it."""

    authentication_classes = [CustomerJWTAuthentication]
    permission_classes = [IsCustomerAccount]

    def post(self, request):
        token = str(request.data.get("token", "")).strip()
        if not token or len(token) > 255:
            return Response({"error": "error.fieldInvalid"}, status=status.HTTP_400_BAD_REQUEST)
        # A phone that changes hands moves to the account now signed in on it.
        DeviceToken.objects.update_or_create(
            token=token, defaults={"account": request.user, "platform": str(request.data.get("platform", ""))[:10]})
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request):
        DeviceToken.objects.filter(account=request.user, token=str(request.data.get("token", ""))).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
