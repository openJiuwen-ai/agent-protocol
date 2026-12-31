"""Reversible local operation used by the OPA integration profile."""


class MeetingFixture:
    """Reversible local meeting store for the integration environment."""

    def __init__(self, *, enabled):
        self.enabled = enabled
        self.bookings = set()

    async def prepare(self, card, operation):
        if not self.enabled or operation != {"type": "reserve_meeting"}:
            raise ValueError("Unsupported reversible operation")
        return self

    async def apply(self, task_id):
        self.bookings.add(task_id)

    async def rollback(self, task_id):
        self.bookings.discard(task_id)
