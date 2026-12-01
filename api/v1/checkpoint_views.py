"""REST API for monthly balance checkpoints. Thin wrapper over
`apps.accounts.checkpoints`, the same service layer the web pages use, so the
two can never disagree about the rules."""

import uuid

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.accounts import checkpoints
from apps.accounts.models import BalanceCheckpoint
from apps.core.api_mixins import UserOwnedQuerysetMixin


class BalanceCheckpointSerializer(serializers.ModelSerializer):
    account_name = serializers.CharField(source="account.name", read_only=True)
    reconciliation_variance = serializers.SerializerMethodField()

    class Meta:
        model = BalanceCheckpoint
        fields = [
            "id", "account", "account_name", "effective_date", "verified_balance", "calculated_balance",
            "reconciliation_variance", "source", "notes", "voided_at", "void_reason", "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_reconciliation_variance(self, obj):
        return str(checkpoints.live_variance(obj)) if obj.is_active else None


class EntrySerializer(serializers.Serializer):
    account = serializers.IntegerField()
    mode = serializers.ChoiceField(choices=checkpoints.MODES, default=checkpoints.MODE_ACTUAL)
    # Kept a string so a missing/blank value is never silently read as zero.
    balance = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class StartMonthSerializer(serializers.Serializer):
    month = serializers.DateField()
    entries = EntrySerializer(many=True, allow_empty=False)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=255, default="")
    operation_key = serializers.UUIDField(required=False)
    preview = serializers.BooleanField(required=False, default=False)


def _fail(exc):
    return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)


class BalanceCheckpointViewSet(UserOwnedQuerysetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = BalanceCheckpoint.objects.select_related("account")
    serializer_class = BalanceCheckpointSerializer
    filterset_fields = ["account", "effective_date"]

    @action(detail=False, methods=["post"], url_path="start-month")
    def start_month(self, request):
        data = StartMonthSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        entries = [dict(e) for e in v["entries"]]
        if v["preview"]:
            plan = checkpoints.build_plan(request.user, v["month"], entries)
            return Response(
                {
                    "errors": plan["errors"],
                    "rows": [
                        {
                            "account": r["account"].pk,
                            "calculated": str(r["calculated"]),
                            "verified": str(r["verified"]),
                            "difference": str(r["difference"]),
                            "already_verified": r["existing"] is not None,
                        }
                        for r in plan["rows"]
                    ],
                }
            )
        try:
            created = checkpoints.start_month(
                user=request.user,
                month=v["month"],
                entries=entries,
                actor=request.user,
                notes=v["notes"],
                operation_key=v.get("operation_key") or uuid.uuid4(),
            )
        except DjangoValidationError as exc:
            return _fail(exc)
        return Response(BalanceCheckpointSerializer(created, many=True).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        cp = self.get_object()
        try:
            updated = checkpoints.update_checkpoint(
                user=request.user,
                checkpoint_id=cp.pk,
                verified_balance=request.data.get("verified_balance"),
                notes=request.data.get("notes"),
                actor=request.user,
            )
        except DjangoValidationError as exc:
            return _fail(exc)
        except BalanceCheckpoint.DoesNotExist:
            return Response({"detail": ["This verified balance was removed."]}, status=status.HTTP_400_BAD_REQUEST)
        return Response(BalanceCheckpointSerializer(updated).data)

    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        cp = self.get_object()
        try:
            voided = checkpoints.void_checkpoint(
                user=request.user, checkpoint_id=cp.pk, reason=request.data.get("reason", ""), actor=request.user
            )
        except DjangoValidationError as exc:
            return _fail(exc)
        except BalanceCheckpoint.DoesNotExist:
            return Response({"detail": ["Already removed."]}, status=status.HTTP_400_BAD_REQUEST)
        return Response(BalanceCheckpointSerializer(voided).data)

