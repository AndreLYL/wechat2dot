"""Shared human-readable status for the CLI and the bound WeChat owner."""


def render(status):
    health = "正常" if status["healthy"] else "需关注：" + "、".join(status["issues"])
    out, inbox = status["outbox"], status["inbox"]
    age = status["context_age_seconds"]
    context = (
        "尚无来信" if age is None else f"{age // 3600} 小时 {(age % 3600) // 60} 分钟"
    )
    message = (
        f"微信 ⇄ DOT：{health}\n"
        f"距最近微信来信：{context}\n"
        f"待发：{out.get('queued', 0)}，等待新来信：{out.get('waiting_context', 0)}，"
        f"已归档分段：{out.get('archived', 0)}，"
        f"待核对：{out.get('uncertain', 0) + inbox.get('uncertain', 0)}，"
        f"失败：{out.get('failed', 0) + inbox.get('failed', 0)}"
    )

    if status.get("version"):
        build = status.get("running_build") or {}
        message += f"\n原生桥 {build.get('version',status['version'])}"
        if build.get("code"):
            message += f" · {build['code']}"
    if out.get("uncertain"):
        message += "\n可能未送达，请到主对话查看。"
    if "push_used" in status:
        budget = status.get("push_budget")
        suffix = "（未设本地上限）" if budget is None else f"/{budget}"
        message += f"\n近 24 小时已用推送 {status['push_used']}{suffix}"
    return message


def exit_code(status):
    if status["healthy"]:
        return 0
    interrupted = {"setup_required", "offline", "auth_required", "account_changed", "dot_protocol_changed", "paused"}
    return 2 if interrupted.intersection(status["issues"]) else 1
