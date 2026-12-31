"""Issue session grants and verify permission events on the Gateway."""
from contextlib import contextmanager
import hmac
import json
import os
import tempfile
import time

from opa_tool_common.collaboration.bindings import BaseBindings as SessionBindings, digest


class Bindings(SessionBindings):
    def permission(self, ctx, rid, event, record=None):
        questions = event.get("questions")
        request = event.get("request_id")
        if (not isinstance(questions, list) or len(questions) != 1 or not request
                or questions[0].get("card_id") != request or not event.get("interrupt_id")
                or event.get("kind") != "permission"):
            raise PermissionError("unbound permission")
        args = questions[0].get("tool_payload")
        if not self.remote:
            path = self._tool_path(ctx.sid, rid, request)
            if not path.exists():
                raise PermissionError("no matching tool")
            record = json.loads(path.read_bytes())
        if (not isinstance(record, list) or len(record) != 2 or not isinstance(record[0], list)
                or len(record[0]) != 5 or not isinstance(record[1], str)):
            raise PermissionError("missing native tool binding")
        body, tag = record
        name = body[3]
        if (not isinstance(args, dict) or not hmac.compare_digest(tag, self._mac(body))
                or body != [ctx.sid, rid, request, name, digest(args)]
                or name not in ctx.options["tools"] or event.get("tool_name", name) != name):
            raise PermissionError("unmatched permission")
        return dict(event, tool_name=name, tool_args=args)

    @contextmanager
    def activate(self, ctx, rid, *, resume=None, resumed_call=None, continuations=None, params=None, waits=None):
        sid = ctx.sid
        body = dict(sid=sid, rid=rid, role=ctx.role, identity=ctx.identity,
                    guide=ctx.guide, deadline=min(ctx.deadline, time.time() + 175))
        if ctx.turn:
            body.update(turn_id=ctx.turn.turn_id, task=ctx.turn.task, card_name=ctx.turn.card_name)
        if waits:
            body["waits"] = waits
        if continuations:
            body["continuations"] = continuations
        if resume:
            body["resumed_from"] = resume
            body["resumed_call"] = resumed_call
        if ctx.options is not None:
            fields = ("tools", "catalog", "segment", "disclosure", "sender", "sender_card", "caller", "send_scopes",
                      "reply_scopes", "reply_context", "trusted_user_turns", "command_access")
            body.update({k: ctx.options[k] for k in fields if k in ctx.options})
        if self.remote:
            body["request"] = self._request(params)
            params["opa_grant"] = [body, self._mac(["grant", body])]
            try:
                yield
            finally:
                params.pop("opa_grant", None)
            return
        path = self._path(sid)
        with tempfile.NamedTemporaryFile(dir=self.root, mode="w", delete=False) as tmp:
            json.dump([body, self._mac(body)], tmp)
        os.replace(tmp.name, path)
        try:
            yield
        finally:
            path.unlink(missing_ok=True)
            for record in self.root.glob(f"{digest(sid, rid)}.*.tool"):
                record.unlink(missing_ok=True)
