"""One in-flight Gateway dispatch per call. E2A checks never re-enter Service."""
import asyncio
import secrets
import time

from . import contracts as api
from opa_tool_common.collaboration.bindings import digest


SHORT_WAIT = 5.0
# Core normally returns a verified pending result after 90s. Leave it time
# to do so. Never synthesize acceptance on a local timeout.
SEND_TIMEOUT = 95.0


async def dispatch_send(dispatch, request, context):
    try:
        async with asyncio.timeout(SEND_TIMEOUT):
            return await dispatch(request, context)
    except TimeoutError as exc:
        raise api.ContractError("submission_unknown") from exc


class BatchWait:
    """Bound to one stream, never shared between sessions or recovered by guessing.

    Wait for the entire batch. Answering a fast sibling early can cause a partial
    resume on the host. Its completed result stays in the original gather.
    """

    def __init__(self):
        self.job = None
        self.waits = {}
        self.seen = set()
        self.interrupts = set()
        self.calls = 0

    async def close(self):
        if self.job is not None:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)

    def _validate(self, events, checks):
        keys = {point.call_key for point in events}
        ids = {point.interrupt_id for point in events}
        if (len(keys) != len(events) or len(ids) != len(events)
                or self.interrupts & ids):
            raise PermissionError("ambiguous or replayed interrupt")
        self.interrupts.update(ids)
        if self.job is None:
            if checks or self.seen & keys:
                raise PermissionError("unexpected OPA check or repeated call")
            self.seen.update(keys)
            self.calls += 1
            return
        if not self.waits or keys != self.waits.keys() or checks.keys() != events.keys():
            raise PermissionError("missing or mixed OPA checks")
        for point, args in events.items():
            expected = self.waits[point.call_key]
            if (checks[point] != expected["ref"] or expected["request"] != point.request_id
                    or expected["binding"] != digest(point.name, point.call_key, args)):
                raise PermissionError("unbound OPA check")

    async def step(self, ctx, events, checks, submit, verify):
        self._validate(events, checks)
        verify()
        if self.job is None:
            self.order = [point.call_key for point in events]
            self.job = asyncio.create_task(submit())
        await asyncio.wait([self.job], timeout=max(0, min(SHORT_WAIT, ctx.deadline - time.time())))
        verify()
        if time.time() >= ctx.deadline:
            raise PermissionError("expired while waiting")
        if self.job.done():
            results = dict(zip(self.order, self.job.result(), strict=True))
            self.job = None
            self.waits = {}
            # The call remains the same, but answer only the latest interrupt.
            answers = []
            for point in events:
                call_id, answer = results[point.call_key]
                answers.append((call_id, dict(answer, interrupt_id=point.interrupt_id)))
            return answers
        self.waits = {}
        for point, args in events.items():
            self.waits[point.call_key] = dict(ref=secrets.token_hex(24), request=point.request_id,
                binding=digest(point.name, point.call_key, args))
        return [(None, dict(request_id=p.request_id, interrupt_id=p.interrupt_id,
                            result=dict(content="", data={"opa_wait": self.waits[p.call_key]["ref"]})))
                for p in events]
