"""In-memory scheduling only. Service owns cursors, verification and durable tasks."""

import asyncio
from .errors import OPAError, RPCError


class SyncPoller:
    def __init__(self, transport):
        self.transport = transport
        self.jobs = {}

    @property
    def count(self):
        return len(self.jobs)

    @staticmethod
    def key(agent, task, node):
        return agent, task["requester_agent"], task["id"], node

    async def watch(self, agent, task, route):
        key = self.key(agent, task, route.node)
        existing = self.jobs.get(key)
        if existing and existing[0] == route:
            return
        if existing:
            await self.unwatch(agent, task, route.node)
        job = asyncio.create_task(self._run(agent, dict(task), route), name="opa-task-sync")
        self.jobs[key] = (route, job)
        def done(t):
            if self.jobs.get(key, (None, None))[1] is t:
                self.jobs.pop(key)
            if not t.cancelled() and t.exception() is not None:
                self.transport._record("sync_failed", peer=route.node)
        job.add_done_callback(done)

    async def unwatch(self, agent, task, node):
        item = self.jobs.pop(self.key(agent, task, node), None)
        if item:
            item[1].cancel()
            await asyncio.gather(item[1], return_exceptions=True)

    async def stop(self):
        jobs = [item[1] for item in self.jobs.values()]
        self.jobs.clear()
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def _run(self, agent, task, route):
        transport = self.transport
        delay = transport.config.poll_interval_s
        while transport._running:
            try:
                progress = await transport.handler.get_sync_progress(
                    local_agent=agent, task=task, peer_node=route.node)
                page = await transport.sync_task(route=route, task=task, after_seq=progress["after_seq"])
                updated = await transport.handler.apply_sync_page(
                    local_agent=agent, task=task, peer_node=route.node, page=page)
                # An applied terminal state alone is not enough: drain all pages first.
                if not page["more"] and updated["terminal"]:
                    return
                if page["more"]:
                    if updated["after_seq"] <= progress["after_seq"]:
                        raise ValueError("Sync page made no cursor progress")
                    await asyncio.sleep(0)
                    continue
                delay = transport.config.poll_interval_s
            except OPAError as exc:
                data = exc.data if isinstance(exc, RPCError) and isinstance(exc.data, dict) else {}
                reason = data.get("reason", getattr(exc, "reason", None))
                if reason in {"not_found", "bad_sender", "bad_signature", "invalid_message",
                              "unsupported_version", "unsupported_endpoint"}:
                    transport._record("sync_rejected", peer=route.node)
                    return
                transport._record("sync_retry", peer=route.node)
                delay = min(delay * 2, transport.config.poll_max_interval_s)
            await asyncio.sleep(delay)
