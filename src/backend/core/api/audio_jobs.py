"""Internal audio worker API with the existing extractor payloads."""

import logging
import math

from lasuite.future.logging import audit
from rest_framework import decorators, serializers, status, viewsets
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from core import audio_jobs
from core.auditing import file_target
from core.authentication.audio_workers import AudioWorkerAuthentication
from core.models import AudioJob, AudioJobModeChoices

logger = logging.getLogger(__name__)


class AudioCompletionSerializer(serializers.Serializer):
    """Validate worker outcomes before changing an attempt."""

    id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=["success", "failure"])
    duration_seconds = serializers.FloatField(required=False, min_value=0)
    error = serializers.CharField(required=False, max_length=1000)
    metadata = serializers.DictField(child=serializers.FloatField(), required=False)

    def create(self, validated_data):
        raise NotImplementedError()

    def update(self, instance, validated_data):
        raise NotImplementedError()

    def validate(self, attrs):
        """Require a finite positive transcoding duration or a failure message."""
        duration = attrs.get("duration_seconds")
        success = attrs["status"] == "success"
        transcoding = self.context["mode"] == AudioJobModeChoices.TRANSCODING
        if success and "error" in attrs:
            raise serializers.ValidationError("Success cannot include an error.")
        if (
            success
            and transcoding
            and (duration is None or not math.isfinite(duration) or duration <= 0)
        ):
            raise serializers.ValidationError(
                "Transcoding success requires a positive finite duration."
            )
        if duration is not None and (not success or not transcoding):
            raise serializers.ValidationError(
                "Only transcoding success includes a duration."
            )
        if not success and not attrs.get("error"):
            raise serializers.ValidationError("Failure requires an error.")
        if any(
            not math.isfinite(value) for value in attrs.get("metadata", {}).values()
        ):
            raise serializers.ValidationError("Metadata values must be finite.")
        return attrs


class AudioJobViewSet(audit.AuditViewMixin, viewsets.GenericViewSet):
    """Claim and complete work with a dedicated token for each processing mode."""

    authentication_classes = [AudioWorkerAuthentication]
    permission_classes = [AllowAny]  # Authentication itself requires the worker token.
    serializer_class = AudioCompletionSerializer

    @decorators.action(
        detail=False, methods=["get"], audit_action="file.audio_job.claim"
    )
    def next(self, request, mode):
        """Return a claimed job or an empty queue response."""
        payload = audio_jobs.claim_next(mode)
        if payload is None:
            self.audit_skip = True
            return Response(status=status.HTTP_204_NO_CONTENT)
        self.audit_details = {"audio_job_id": payload["id"]}
        self.audit_target = payload["audit_context"]["target"]
        self.audit_user_target = payload["audit_context"]["actor"]
        return Response(payload)

    def get_audit_fields(self, status_code, error=None):
        """Include the worker mode and authentication method in the audit event."""
        fields = super().get_audit_fields(status_code, error)
        fields["mode"] = self.kwargs["mode"]
        fields["auth_method"] = "bearer"
        return fields

    @decorators.action(
        detail=False, methods=["post"], audit_action="file.audio_job.complete"
    )
    def complete(self, request, mode):
        """Persist one completion and schedule its successor after commit."""
        serializer = self.serializer_class(data=request.data, context={"mode": mode})
        serializer.is_valid(raise_exception=True)
        self.audit_details = {
            "audio_job_id": str(serializer.validated_data["id"]),
            "reported_status": serializer.validated_data["status"],
        }
        try:
            job = AudioJob.objects.select_related("file__creator").get(
                pk=serializer.validated_data["id"], mode=mode
            )
            self.audit_target = file_target(job.file)
            self.audit_user_target = job.file.creator
            audio_jobs.complete_job(job, serializer.validated_data)
        except AudioJob.DoesNotExist as exc:
            raise NotFound() from exc
        except audio_jobs.AudioFileUnavailable as exc:
            logger.info(
                "Discarded %s completion for audio job %s: %s",
                mode,
                serializer.validated_data["id"],
                exc,
            )
            return Response({"detail": str(exc)}, status=status.HTTP_410_GONE)
        except audio_jobs.AudioJobConflict as exc:
            logger.warning(
                "Rejected %s completion for audio job %s (reported_status=%s): %s",
                mode,
                serializer.validated_data["id"],
                serializer.validated_data["status"],
                exc,
            )
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({"message": "Attempt completed."})
