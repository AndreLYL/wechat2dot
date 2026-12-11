"""Persist incident age and the last alert across service restarts."""
import logging

LABELS = {
    "wx_login": ("微信登录已过期，请重新扫码。", "微信登录已恢复。"),
    "wx_poll": ("微信轮询已连续失败 10 分钟，请查看 status。", "微信轮询已恢复。"),
    "dot_login": ("DOT 需要重新登录，请运行 wechat2dot login。", "DOT 登录已恢复。"),
    "dot_poll": ("DOT 房间读取已连续失败 10 分钟，请查看 status。", "DOT 房间读取已恢复。"),
}


def update(store, key, failed):
    """Return true only when a new notification is due."""
    meta = "incident." + key
    now = store.clock()
    with store._transaction():
        episode = store.get(meta)
        if not failed and not episode:
            return False
        if not failed:
            # A queued alert can outlive its incident when quota or the delivery window is closed.
            store.db.execute("""UPDATE native_out SET state='expired',body='null' WHERE
                source GLOB ? AND state IN ('queued','waiting_context')""", ("alert:"+key+"_alert:*",))
            store.put(meta, None)
            if episode["reported"] is None:
                return False
            code, text = key + "_recovered", LABELS[key][1]
        else:
            if episode is None:
                store.db.execute("""UPDATE native_out SET state='expired',body='null' WHERE
                    source GLOB ? AND state IN ('queued','waiting_context')""", ("alert:"+key+"_recovered:*",))
                episode = {"since": now, "reported": None}
                store.put(meta, episode)
            if key.endswith("_poll") and now - episode["since"] < 600:
                return False
            if episode["reported"] is not None and now - episode["reported"] < 3600:
                return False
            episode["reported"] = now
            store.put(meta, episode)
            code, text = key + "_alert", LABELS[key][0]
        store.event(code)
        logging.getLogger(__name__).warning("%s", text)
        # A broken WeChat login/connection cannot carry its own alert. Its recovery can.
        if not failed or key.startswith("dot_"):
            # Multiple reminders that could not be sent during the same outage coalesce.
            pending = store.db.execute(
                "SELECT 1 FROM native_out WHERE source LIKE ? AND state IN ('queued','waiting_context')",
                ("alert:" + code + ":%",)).fetchone()
            if not pending:
                store.notice(f"alert:{code}:{int(now)}", text)
        return True
