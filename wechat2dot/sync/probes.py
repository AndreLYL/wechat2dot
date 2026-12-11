"""Minimal probe telemetry. Candidate content fingerprints never leave memory."""

from collections import OrderedDict
import hashlib

PROBE_SOURCE = "interaction-probe:"
PROBE_TTL = 15


class GrowthSamples:
    def __init__(self):
        self.pending = OrderedDict()

    def observe(self, store, mid, text, streaming):
        previous = self.pending.pop(mid, None)
        prefix = hashlib.sha256(text.encode()).digest()
        self.pending[mid] = (len(text), prefix)
        if len(self.pending) > 64:
            self.pending.popitem(last=False)
        if not previous:
            if streaming:
                store.event("probe_stream_seen")
            return
        length, digest = previous
        if (
            length
            and len(text) > length
            and hashlib.sha256(text[:length].encode()).digest() == digest
        ):
            store.event("probe_body_growth")
            if streaming:
                store.event("probe_stream_growth")
