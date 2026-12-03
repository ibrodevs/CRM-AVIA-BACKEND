from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from accounts.models import User
from accounts.permissions import require


class StaffDirectorySerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(source="get_full_name", read_only=True)

    class Meta:
        model = User
        fields = ["id", "full_name", "email", "position"]
        read_only_fields = fields


class StaffDirectoryView(GenericAPIView):
    """Assignment choices without administrative profile or permission disclosure."""

    permission_classes = [require("orders.view", "users.manage")]
    serializer_class = StaffDirectorySerializer

    def get(self, request):
        rows = User.objects.filter(
            tenant_id=request.user.tenant_id, status=User.Status.ACTIVE, archived_at__isnull=True
        ).order_by("last_name", "first_name", "email")
        return Response({"results": self.get_serializer(rows, many=True).data})
