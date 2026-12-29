"""Correlation timestamps only: no message bodies, credentials or callback URLs."""
import math

from .errors import BridgeError

STAGES={'local_probe','reply_dispatch','received','event_enqueued','event_start','event_result','reply_queued','send_start','send_result','weixin_accepted','read_dispatch','read_thread_start','read_start','read_result','reply_tool_result'}


def record(store,mid,stage,*,at=None,outcome=None,elapsed_ms=None,reply_id=None):
    if stage not in STAGES:raise BridgeError('invalid_timing_stage')
    with store.lock:
        if not store.db.execute('SELECT 1 FROM messages WHERE id=?',(mid,)).fetchone():return
        store.db.execute('INSERT INTO message_timeline(message_id,stage,at,outcome,elapsed_ms,reply_id) VALUES(?,?,?,?,?,?)',
                         (mid,stage,store.clock() if at is None else at,outcome,elapsed_ms,reply_id))


def _phase_summary(samples):
    # Negative wall-clock differences (including overlapping requests)
    # are reported separately and never clamped to zero.
    valid = sorted(v for v in samples if v is not None and math.isfinite(v) and v >= 0)
    negative = sum(v is not None and math.isfinite(v) and v < 0 for v in samples)

    def percentile(p):
        if not valid:
            return None
        i = (len(valid) - 1) * p
        lo = int(i)
        return round(valid[lo] + (valid[math.ceil(i)] - valid[lo]) * (i - lo), 3)

    return {"n": len(valid), "missing": len(samples) - len(valid) - negative, "negative": negative,
            "p50": percentile(.50), "p95": percentile(.95)}


def _summary(rows):
    groups = {}
    for kind in ("text", "media", "local_probe"):
        selected = [r for r in rows if r["kind"] == kind]
        if not selected:
            continue
        groups[kind] = {
            "messages": len(selected),
            "callback_retried": sum(r["callback_attempts"] > 1 for r in selected),
            "callback_unacknowledged": sum(r["callback_attempts"] > 0 and
                                            r["timestamps_unix"]["callback_acknowledged"] is None for r in selected),
            "no_final_queued": sum(r["final_status"] is None for r in selected),
            "final_unaccepted": sum(r["final_status"] not in (None, "accepted") for r in selected),
            "final_failed": sum(r["final_status"] == "failed" for r in selected),
            "final_uncertain": sum(r["final_status"] == "uncertain" for r in selected),
            "final_within_3s": sum(0 <= r["phase_ms"]["receive_to_final_complete"] <= 3000
                                   for r in selected if r["phase_ms"]["receive_to_final_complete"] is not None),
            "phase_ms": {key: _phase_summary([r["phase_ms"][key] for r in selected])
                         for key in selected[0]["phase_ms"]},
        }
    # Only the above fixed keys, numbers and nulls cross this boundary.
    return {"messages": len(rows), "groups": groups}


def report(store,limit=10,message_id=None,*,summary=False):
    if type(limit) is not int or not 1<=limit<=100:raise BridgeError('invalid_limit')
    with store.lock:
        rows=store.db.execute('SELECT id,created_at FROM messages WHERE id=?' if message_id else 'SELECT id,created_at FROM messages ORDER BY rowid DESC LIMIT ?', (message_id if message_id else limit,)).fetchall()
        output=[]
        for m in rows:
            mid=m['id']
            timeline=[dict(r) for r in store.db.execute('SELECT stage,at,outcome,elapsed_ms,reply_id FROM message_timeline WHERE message_id=? ORDER BY id',(mid,))]
            calls=[dict(r) for r in store.db.execute('SELECT name,outcome,started_at,created_at AS completed_at,elapsed_ms FROM tool_calls WHERE message_id=? ORDER BY id',(mid,))]
            def first(stage,outcome=None):
                return next((r['at'] for r in timeline if r['stage']==stage and (outcome is None or r['outcome']==outcome)),None)
            read_trace=next((r for r in timeline if r['stage']=='read_result' and r['outcome']=='ok'),None)
            read_thread=next((r for r in timeline if r['stage']=='read_thread_start'),{})
            reply_trace=next((r for r in timeline if r['stage']=='reply_tool_result' and r['outcome']=='ok'),None)
            read=next((r for r in calls if r['name']=='read_weixin_message' and r['outcome']=='ok'),{})
            reply=next((r for r in calls if r['name'] in ('reply_weixin_message','reply_weixin_attachment') and r['outcome']=='ok'),{})
            if read_trace:read={'started_at':first('read_start','ok'),'completed_at':read_trace['at'],'elapsed_ms':read_trace['elapsed_ms']}
            if reply_trace:reply={'elapsed_ms':reply_trace['elapsed_ms']}
            # Track the first final reply independently of progress, notices
            # and later follow-ups. Only confirm completion when every part
            # has a recorded API acceptance. Manual resolution is not a sample.
            final = store.db.execute("""SELECT client_id,status,
                (SELECT count(*) FROM reply_parts p WHERE p.reply_id=r.client_id) AS parts
                FROM replies r WHERE message_id=? AND final=1 AND is_notice=0 ORDER BY rowid LIMIT 1""",
                                     (mid,)).fetchone()
            final_trace = [r for r in timeline if final and r["reply_id"] == final["client_id"]]
            queued = next((r["at"] for r in final_trace if r["stage"] == "reply_queued"), None)
            dispatch = next((r for r in final_trace if r["stage"] == "reply_dispatch"
                             and queued is not None and r["at"] <= queued), {})
            accepted = [r["at"] for r in final_trace if r["stage"] == "weixin_accepted"]
            complete = accepted and final["status"] == "accepted" and len(accepted) == final["parts"]
            ack = next((r for r in timeline if r["stage"] == "event_result" and r["outcome"] == "acknowledged"), {})
            kind = "text"
            if first("local_probe") is not None:
                kind = "local_probe"
            elif store.db.execute("""SELECT 1 FROM attachments WHERE message_id=?
                                    UNION ALL SELECT 1 FROM attachment_links WHERE message_id=? LIMIT 1""",
                                  (mid, mid)).fetchone():
                kind = "media"
            times={'wechat_created':m['created_at'],'bridge_received':first('received'),'event_enqueued':first('event_enqueued'),
                   'event_started':first('event_start'),'callback_acknowledged':first('event_result','acknowledged'),
                   'read_dispatched':first('read_dispatch'),'read_thread_started':read_thread.get('at'),
                   'read_started':read.get('started_at'),'read_completed':read.get('completed_at'),
                   'reply_queued':first('reply_queued'),'send_started':first('send_start'),'weixin_first_accepted':first('weixin_accepted'),
                   'final_dispatched':dispatch.get("at"),'final_queued':queued,
                   'final_send_started':next((r['at'] for r in final_trace if r['stage']=='send_start'),None),
                   'final_first_accepted':accepted[0] if accepted else None,
                   'final_completed':accepted[-1] if complete else None}
            def delta(a,b):
                return round((times[b]-times[a])*1000,3) if times[a] is not None and times[b] is not None else None
            output.append({'message_id':mid,'kind':kind,'final_status':final["status"] if final else None,
                'callback_attempts':sum(r['stage']=='event_start' for r in timeline),
                'timestamps_unix':times,'phase_ms':{
                'receive_to_enqueue':delta('bridge_received','event_enqueued'),
                'enqueue_to_event_start':delta('event_enqueued','event_started'),
                'callback_http':ack.get("elapsed_ms"),
                'receive_to_event':delta('bridge_received','event_started'),
                'event_to_ack_including_retries':delta('event_started','callback_acknowledged'),
                'callback_to_read':delta('callback_acknowledged','read_started'),
                'callback_to_dispatch':delta('callback_acknowledged','read_dispatched'),
                'dispatch_to_read_thread':read_thread.get('elapsed_ms'),
                'read_server':read.get('elapsed_ms'),'read_to_reply_queue':delta('read_started','reply_queued'),
                'reply_tool_server':reply.get('elapsed_ms'),'queue_to_send':delta('reply_queued','send_started'),
                'send_to_first_accept':delta('send_started','weixin_first_accepted'),
                'receive_to_first_accept':delta('bridge_received','weixin_first_accepted'),
                'read_to_final_reply_queue':delta('read_started','final_queued'),
                'read_complete_to_final_dispatch':delta('read_completed','final_dispatched'),
                'final_dispatch_to_thread':dispatch.get("elapsed_ms"),
                'final_dispatch_to_queue':delta('final_dispatched','final_queued'),
                'final_queue_to_send':delta('final_queued','final_send_started'),
                'final_send_to_first_accept':delta('final_send_started','final_first_accepted'),
                'receive_to_final_first_accept':delta('bridge_received','final_first_accepted'),
                'receive_to_final_complete':delta('bridge_received','final_completed')},
                'timeline':timeline,'tool_calls':calls})
        if summary:
            return _summary(output)
        return {'messages':output,'notes':['Local timestamps use the bridge clock; wechat_created uses the sender clock and is not used for local durations.',
            'Null means not observed, including messages from before instrumentation. Negative cross-stage durations may occur when a read precedes callback completion.',
            'Dispatch phases describe the first instrumented validated read request; thread queue time uses a monotonic clock. Successful read timing may describe another request.',
            'Final timings cover the first non-notice final reply on the primary message only. Completion requires recorded acceptance of every part and does not confirm phone delivery.',
            'Tool server time excludes platform scheduling, Tunnel transit and client rendering. First acceptance does not establish final delivery or completion of all reply parts.']}
