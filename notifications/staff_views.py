from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Staff

from .models import StaffDeviceToken


class StaffDeviceView(APIView):
    """POST {token, [platform]} registers the signed-in staff member's phone; DELETE {token} removes it."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not isinstance(request.user, Staff):
            return Response({"error": "error.forbidden"}, status=status.HTTP_403_FORBIDDEN)
        token = str(request.data.get("token", "")).strip()
        if not token or len(token) > 255:
            return Response({"error": "error.fieldInvalid"}, status=status.HTTP_400_BAD_REQUEST)
        # A shared phone moves to whoever signed in on it last.
        StaffDeviceToken.objects.update_or_create(
            token=token, defaults={"staff": request.user, "platform": str(request.data.get("platform", ""))[:10]})
        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request):
        if isinstance(request.user, Staff):
            StaffDeviceToken.objects.filter(staff=request.user, token=str(request.data.get("token", ""))).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
