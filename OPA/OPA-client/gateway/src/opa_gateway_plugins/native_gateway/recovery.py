"""Owner-only session management for the single-account local Web extension."""
import asyncio

from opa_service import Context

from .owner_views import owner_view


def register_recovery(channel, runtime, account):
    transport = runtime.registry_transport
    center = transport.center
    agent = center.accounts[account]
    client = runtime.bridge.clients[agent]
    lock = asyncio.Lock()

    def status():
        binding = center.sessions.get(agent)
        connection = client.opa_connection
        logged_in = bool(binding and not binding.expired)
        if not connection or not transport.ready:
            state = "disconnected"
        elif not logged_in:
            state = "login_required"
        elif center.is_active(agent, connection[1]):
            state = "online"
        else:
            state = "recovering"
        return dict(account=account, agent=agent, state=state, userOnline=logged_in,
                    agentOnline=state == "online", expiresAt=binding.session_end if binding else None)

    def authorized(ws, params):
        return (getattr(ws, "verified_user_id", None) == account and not getattr(ws, "is_http_outbound", False)
                and not getattr(ws, "closed", False) and isinstance(params, dict))

    async def view(ws, req_id, params, session_id, user_id=None):
        binding = center.sessions.get(agent)
        if not authorized(ws, params) or lock.locked() or not binding or binding.expired:
            await channel.send_response(ws, req_id, ok=False, error="forbidden")
            return
        try:
            payload = await owner_view(runtime, agent, params)
            if (center.sessions.get(agent) is not binding or binding.expired or lock.locked()
                    or not authorized(ws, params)):
                raise PermissionError()
        except Exception:
            await channel.send_response(ws, req_id, ok=False, error="view_unavailable")
            return
        await channel.send_response(ws, req_id, ok=True, payload=payload)

    async def handle(ws, req_id, params, session_id, user_id=None):
        if not authorized(ws, params):
            await channel.send_response(ws, req_id, ok=False, error="forbidden")
            return
        if not params:
            await channel.send_response(ws, req_id, ok=True, payload=status())
            return
        logout = params == {"action": "logout"}
        password = params.pop("password", None) if not logout else None
        if lock.locked() or (not logout and (params or not isinstance(password, str) or not 0 < len(password) <= 1024)):
            await channel.send_response(ws, req_id, ok=False, error="invalid_or_busy")
            return
        async with lock:
            try:
                if logout:
                    confirmed = await runtime.bridge.logout(agent)
                    payload = dict(status(), logoutConfirmed=confirmed)
                else:
                    if status()["state"] in {"login_required", "recovering"}:
                        async with asyncio.timeout(30):
                            await runtime.service.dispatch(
                                dict(type="login", credentials=dict(username=account, password=password)),
                                Context("login", connection=client.opa_connection[1]))
                    payload = status()
            except Exception:
                await channel.send_response(ws, req_id, ok=False, error="logout_failed" if logout else "login_failed")
                return
        await channel.send_response(ws, req_id, ok=True, payload=payload)

    channel.register_method("opa.session.view", view, local_only=True)
    channel.register_method("opa.session.recover", handle, local_only=True)
