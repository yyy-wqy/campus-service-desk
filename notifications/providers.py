"""Process-local simulated sender for task 38 (#65) acceptance.

Configure it only for development or tests. It reports provider acceptance
with a synthetic reference and never claims real delivery; task 40 (#66)
provides the SMTP adapter and response/query validation.
"""

from uuid import uuid4

from .contracts import DeliveryResult, DeliveryStatus


class SimulatedNotificationProvider:
    """In-memory sender that is deliberately unable to prove real delivery."""

    idempotent_retry_supported = False

    def __init__(self):
        self.requests = []

    def send(self, request):
        self.requests.append(request)
        return DeliveryResult(
            request.key,
            DeliveryStatus.ACCEPTED,
            provider_reference=f"sim-{uuid4().hex}",
        )

    def lookup(self, delivery):
        return None
