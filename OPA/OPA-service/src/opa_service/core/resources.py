"""Transactional per-task and per-owner accounting. All day boundaries use UTC."""
import math
from contextlib import contextmanager

from .ledger import TERMINAL
from .protocol import owner


class BudgetExceeded(PermissionError):
    pass


class Resources:
    def __init__(self, ledger, clock, limits, wake):
        self.db, self.clock, self.wake = ledger, clock, wake
        self.limits = dict(limits or {})
        allowed = {"fanout", "concurrent", "per_sender", "daily_tasks", "tokens", "daily_tokens",
                   "active_seconds", "daily_active_seconds"}
        if self.limits.keys() - allowed or any(
                type(n) not in (int, float) or not math.isfinite(n) or n <= 0
                or (not k.endswith("seconds") and type(n) != int) for k, n in self.limits.items()):
            raise ValueError("invalid resource limits")
        self.metered = bool(self.limits.keys() & {"tokens", "daily_tokens"})
        self.running = {}
        self.unreported = set()

    def day(self, account, now):
        key = [account, int(now // 86400)]
        return self.db.get("daily", key) or dict(key=key, tasks=0, tokens=0, active_seconds=0)

    def check(self, usage, daily):
        for field in ("tokens", "active_seconds"):
            if (usage.get(field, 0) >= self.limits.get(field, math.inf)
                    or daily[field] >= self.limits.get("daily_" + field, math.inf)):
                raise BudgetExceeded(field)
        if self.metered and (usage.get("unverified") or daily.get("unverified")):
            raise BudgetExceeded("usage unavailable")

    def admit(self, msg, now):
        if msg["kind"] != "request":
            return
        account = owner(msg["to"])
        daily = self.day(account, now)
        usage = self.db.get("usage", msg["task"])
        self.check(usage or {}, daily)
        if self.db.get("in", msg["task"]):
            return
        if daily["tasks"] >= self.limits.get("daily_tasks", math.inf):
            raise BudgetExceeded("daily_tasks")
        if self.limits.keys() & {"concurrent", "per_sender"}:
            active = [t for t in self.db.rows("in") if t["state"] not in TERMINAL
                      and owner(t["request"]["to"]) == account
                      and not self.db.get("inbox", t["cid"])["closed"]]
            sender = msg["from"]["agent"]
            if (len(active) >= self.limits.get("concurrent", math.inf)
                    or sum(t["request"]["from"]["agent"] == sender for t in active)
                    >= self.limits.get("per_sender", math.inf)):
                raise BudgetExceeded("concurrent")
        daily["tasks"] += 1
        self.db.put("daily", daily["key"], daily)
        self.db.put("usage", msg["task"], dict(owner=account, tokens=0, active_seconds=0))

    def recover(self):
        with self.db.transaction():
            for record in self.db.rows("unreported"):
                self._mark_missing(record)

    def _mark_missing(self, record):
        daily = self.day(record["owner"], record["start"])
        usage = self.db.get("usage", record["task"]) or dict(owner=record["owner"], tokens=0, active_seconds=0)
        self.db.put("daily", daily["key"], dict(daily, unverified=True))
        self.db.put("usage", record["task"], dict(usage, unverified=True))
        self.db.delete("unreported", record["claim"])

    def expect(self, ctx):
        if self.metered and ctx.claim not in self.unreported:
            with self.db.transaction():
                self.db.put("unreported", ctx.claim, dict(claim=ctx.claim, task=ctx.task,
                            start=self.clock(), owner=owner(ctx.agent)))
            self.unreported.add(ctx.claim)

    def require_report(self, ctx):
        if ctx.claim in self.unreported:
            self.report(ctx, ctx.claim, None)

    def start(self, ctx):
        self.running[ctx.claim] = [ctx, self.clock(), 0]
        self.wake.set()

    def flush(self, now):
        # Charge intervals before changing the in-memory clocks.
        updates = []
        with self.db.transaction():
            for entry in self.running.values():
                ctx, start, paused = entry
                if paused or now <= start:
                    continue
                account = owner(ctx.agent)
                usage = self.db.get("usage", ctx.task) or dict(owner=account, tokens=0, active_seconds=0)
                usage["active_seconds"] += now - start
                self.db.put("usage", ctx.task, usage)
                while start < now:
                    daily = self.day(account, start)
                    end = min(now, (daily["key"][1] + 1) * 86400)
                    daily["active_seconds"] += end - start
                    self.db.put("daily", daily["key"], daily)
                    start = end
                updates.append(entry)
        for entry in updates:
            entry[1] = now

    def stop(self, ctx):
        self.flush(self.clock())
        self.running.pop(ctx.claim, None)
        if ctx.claim in self.unreported:
            with self.db.transaction():
                self._mark_missing(self.db.get("unreported", ctx.claim))
            self.unreported.discard(ctx.claim)
        self.wake.set()

    @contextmanager
    def pause(self, ctx):
        entry = self.running.get(ctx.claim)
        if not entry:
            yield
            return
        self.flush(self.clock())
        entry[2] += 1
        self.wake.set()
        try:
            yield
        finally:
            entry[2] -= 1
            entry[1] = self.clock()
            self.wake.set()

    def report(self, ctx, operation, tokens):
        if not operation or (tokens is not None and (type(tokens) != int or tokens < 0)):
            raise ValueError("invalid usage report")
        key = [ctx.task, ctx.request_id, operation]
        account = owner(ctx.agent)
        with self.db.transaction():
            prior = self.db.get("meter", key)
            usage = self.db.get("usage", ctx.task) or dict(owner=account, tokens=0, active_seconds=0)
            daily = self.day(account, self.clock())
            if prior:
                if tokens != prior["tokens"]:
                    raise ValueError("conflicting usage report")
            else:
                for record in (usage, daily):
                    if tokens is None:
                        record["unverified"] = True
                    else:
                        record["tokens"] += tokens
                self.db.put("usage", ctx.task, usage)
                self.db.put("daily", daily["key"], daily)
                self.db.put("meter", key, dict(tokens=tokens))
            self.db.delete("unreported", ctx.claim)
        self.unreported.discard(ctx.claim)
        self.wake.set()
        self.check(usage, daily)

    def remaining(self, task):
        account = owner(task["request"]["to"])
        usage = self.db.get("usage", task["task"]) or {}
        daily = self.day(account, self.clock())
        try:
            self.check(usage, daily)
        except BudgetExceeded:
            return 0
        count = sum(not paused and owner(ctx.agent) == account for ctx, _, paused in self.running.values())
        return min(self.limits.get("active_seconds", math.inf) - usage.get("active_seconds", 0),
                   (self.limits.get("daily_active_seconds", math.inf) - daily["active_seconds"]) / max(count, 1))
