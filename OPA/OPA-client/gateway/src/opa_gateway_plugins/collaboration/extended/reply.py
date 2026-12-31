"""Verified business facts for a single inbound task. No raw messages in the Client ledger."""
from copy import deepcopy
from dataclasses import asdict
import json
import time

from opa_tool_common.collaboration.contract_adapter import text_parts


def within_limit(history):
    return len(json.dumps(history, ensure_ascii=False).encode()) <= 16384


class ReplyEvidence:
    def __init__(self):
        self._questions = {}

    def close(self, sid):
        for key in list(self._questions):
            if key[0] == sid:
                del self._questions[key]

    def bind(self, sid, identity, turn, message):
        """Only an accepted ask can connect two verified messages. A gap needs confirmation."""
        now = time.time()
        for key, item in list(self._questions.items()):
            if item[0] <= now:
                del self._questions[key]
        previous = self._questions.get((sid, identity, turn.task))
        seq = message.get("seq")
        complete = type(seq) is int and seq == 1 and previous is None
        history = []
        if previous and type(seq) is int and seq == previous[1] + 1:
            _, _, complete, history = previous
            history = deepcopy(history)
        try:
            parts = list(text_parts(message["parts"]))
        except ValueError:
            parts = []
            complete = False
        history.append(dict(request=parts))
        if not within_limit(history):
            history, complete = [], False
        return dict(turn=asdict(turn), seq=seq, complete=complete, history=history)

    @staticmethod
    def owner_answer(ctx, question, answer):
        """A verified Service answer is a fact for this turn, never a policy change."""
        evidence = ctx.options["reply_context"]
        if evidence["turn"] != asdict(ctx.turn):
            raise PermissionError("owner answer belongs to another turn")
        if not evidence["complete"]:
            return
        facts = [*evidence.get("owner_answers", []), dict(question=question, answer=answer)]
        updated = dict(evidence, owner_answers=facts)
        if not within_limit(updated):
            updated = dict(evidence, complete=False)
            updated.pop("owner_answers", None)
        # Replace the snapshot rather than mutating a previously issued grant.
        # committed() only carries external question history into the next turn.
        ctx.options["reply_context"] = updated

    def committed(self, ctx, args):
        key = (ctx.sid, ctx.identity, ctx.turn.task)
        self._questions.pop(key, None)
        evidence = ctx.options.get("reply_context")
        if args.get("type") != "ask" or not evidence or type(evidence.get("seq")) is not int:
            return
        try:
            question = list(text_parts(args["content"]))
        except ValueError:
            return
        history = deepcopy(evidence["history"])
        missing = args.get("missing", [])
        if any("schema" in item for item in missing):
            return  # Opaque metadata cannot be used as a verified text-only question.
        history.append(dict(question=question, missing=deepcopy(missing)))
        if not within_limit(history):
            return
        self._questions[key] = (ctx.deadline, evidence["seq"], evidence["complete"], history)


def describe_fields(fields):
    lines = []
    for field in fields:
        label = "必填" if field["required"] else "选填"
        lines.append(f'需补充 {field["path"]}（{label}）')
        if "schema" in field:
            lines.append(json.dumps(field["schema"], ensure_ascii=False))
    return "\n".join(lines)


def owner_history(ctx):
    """Project only the request and previous questions. Never expose grants or owner answers."""
    info = ctx.options.get("reply_context")
    if not info:
        return [], False
    rows = []
    for entry in info["history"]:
        field = "request" if "request" in entry else "question"
        rows.append(dict(kind=field, texts=list(entry[field])))
        if entry.get("missing"):
            rows[-1]["missing"] = describe_fields(entry["missing"])
    return rows, info["complete"]


def owner_context(ctx):
    """Readable fallback for text-only consumers of the same approval."""
    if not ctx.options.get("reply_context"):
        return ""
    rows, complete = owner_history(ctx)
    lines = ["", "委托人 " + ctx.sender]
    if ctx.options.get("sender_card"):
        lines.append("委托名片 " + ctx.options["sender_card"])
    if not complete:
        lines.append("委托记录不完整，请先核对。")
    for row in rows:
        lines.append("对方的请求" if row["kind"] == "request" else "秘书此前的补问")
        lines.extend(row["texts"])
        if row.get("missing"):
            lines.append(row["missing"])
    lines.append(f"接待名片 {ctx.turn.card_name} · 任务 {ctx.turn.task}")
    return "\n".join(lines)
