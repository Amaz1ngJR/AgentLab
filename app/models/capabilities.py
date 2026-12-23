"""Route-local capability evidence. No probing or persistent credential cache."""
from dataclasses import dataclass
from time import monotonic


@dataclass(frozen=True)
class Capability:
    """None means unknown, not denied. Expiry uses monotonic seconds."""

    supported: bool | None = None
    source: str = "unknown"
    expires_at: float | None = None


class CapabilityCache:
    def __init__(self, clock=monotonic, ttl=600):
        self._clock = clock
        self._ttl = ttl
        self._records: dict[tuple, Capability] = {}

    def clear(self):
        self._records.clear()

    def record(self, scope, endpoint, supported):
        self._records[scope, endpoint] = Capability(supported, "response", self._clock() + self._ttl)

    def get(self, scope, endpoint):
        record = self._records.get((scope, endpoint))
        if record and self._clock() < record.expires_at:
            return record
        return Capability()

    def native_compaction(self, scope):
        # A missing /compact route says nothing about Responses streaming.
        dedicated = self.get(scope, "compact")
        stream = self.get(scope, "stream_compaction")
        if dedicated.supported is True:
            return dedicated
        if stream.supported is True:
            return stream
        if dedicated.supported is False and stream.supported is False:
            return Capability(False, "response", min(dedicated.expires_at, stream.expires_at))
        return Capability()
