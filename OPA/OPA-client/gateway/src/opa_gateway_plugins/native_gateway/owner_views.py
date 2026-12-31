"""Read-only local Web views. Identity and storage locations come from the Gateway."""
from opa_gateway_plugins.calendars import CalendarIdentity, NotConfigured, calendar_for


def secretary_page(service, agent, params):
    db = service.db
    if params == {"view": "secretary"}:
        sessions = []
        for row in reversed(db.rows("inbox")):
            if row["agent"] != agent:
                continue
            profile = row["profile_id"]
            if db.codec:
                profile = db.codec.name(profile)
            sessions.append(dict(id=row["cid"], sender=row["sender"], profile=profile,
                                 closed=row["closed"] or row["expires"] <= service.clock()))
        return {"sessions": sessions}

    cid = params.get("conversation")
    before = params.get("before")
    if (params.keys() - {"view", "conversation", "before"} or not isinstance(cid, str) or not cid
            or ("before" in params and (not isinstance(before, str) or not before))):
        raise ValueError()
    relation = db.get("inbox", cid)
    if not relation or relation["agent"] != agent:
        raise PermissionError()

    # 'in' holds only the most recent request per task. 'received' preserves every
    # round in acceptance order. Pair by reply_to, independent of peer clock skew.
    replies = {}
    for task in db.rows("in"):
        if task["cid"] == cid:
            for event in task["events"]:
                replies.setdefault(event["reply_to"], []).append(event)
    messages = []
    for saved in db.rows("received"):
        request = saved["msg"]
        if (request["kind"] != "request" or request["conversation_id"] != cid
                or request["to"] != agent or request["from"]["agent"] != relation["sender"]):
            continue
        messages.append(request)
        messages.extend(replies.get(request["id"], ()))
    if before:
        end = next((i for i, msg in enumerate(messages) if msg["id"] == before), None)
        if end is None:
            raise ValueError()
        messages = messages[:end]
    page = messages[-50:]
    return dict(before=page[0]["id"] if len(messages) > 50 else None,
                messages=[dict(kind=msg["kind"], at=msg["created_at"],
                               text="\n".join(p["text"] for p in msg["parts"] if p["type"] == "text"))
                          for msg in page])


async def owner_view(runtime, agent, params):
    if params.get("view") == "secretary":
        return secretary_page(runtime.service, agent, params)
    if params.get("view") != "calendar" or set(params) != {"view", "month"}:
        raise ValueError()
    username, owner = runtime.registry_transport.center.identity(agent)
    identity = CalendarIdentity(agent.rsplit("@", 1)[1], username, owner, getattr(runtime, "user_revision", ""))
    return await month_view(identity, params["month"])


async def month_view(identity, month):
    try:
        calendar = calendar_for(identity)
    except NotConfigured:
        return {"configured": False}
    events = await calendar.month(month)
    return {"configured": True, "provider": calendar.name, "events": events}
