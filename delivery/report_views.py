from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsOwnerOrManager
from reports.filters import branch_datetime_bounds, parse_date_range

from .reports import delivery_report


class DeliveryReportView(APIView):
    """GET ?preset=today|yesterday|this_week|this_month|last_N_days or ?from=&to= (YYYY-MM-DD, branch time).
    With no range at all it reports today."""

    permission_classes = [IsOwnerOrManager]

    def get(self, request):
        from_date, to_date = parse_date_range(request, default_days=1)
        start, end = branch_datetime_bounds(request.user.branch, from_date, to_date)
        return Response({"from": from_date, "to": to_date, **delivery_report(request.user.branch, start, end)})
