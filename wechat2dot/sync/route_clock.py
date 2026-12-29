"""Keep reply classification on one clock without extending iLink credentials."""

import math


def receipt(store, ctx, now, window, offset=None):
    """Return the current context's local receipt time, or None outside the reply window.

    The sender clock may be ahead of the bridge. A stale/replayed message must
    not turn into a fresh reply window merely because it was downloaded now.
    """
    row = store.db.execute(
        """SELECT at FROM message_timeline WHERE message_id=? AND stage='received'
           ORDER BY id LIMIT 1""",
        (ctx["context_id"],),
    ).fetchone()
    created = ctx["created_at"]
    observed = row[0] if row else created
    if not (
        math.isfinite(observed)
        and math.isfinite(created)
        and 0 <= now - observed <= window
    ):
        return None
    if offset is None:
        offset = store.get("dot_clock_offset")
    # Unknown timestamps fall back to the bridge clock in the transport.
    # For genuine remote timestamps bound freshness by BOTH observations.
    if observed != created:
        skew = (
            offset if isinstance(offset, (int, float)) and math.isfinite(offset) else 0
        )
        remote_age = now + skew - created
        if remote_age > window or remote_age < -5:
            return None
    return observed
