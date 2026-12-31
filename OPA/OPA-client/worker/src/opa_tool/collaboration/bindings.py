"""Worker session grants shared by the Rail, tools and AgentServer hook."""
import hmac
import json
import os
from pathlib import Path
import tempfile
import time

from opa_tool_common.collaboration.bindings import BaseBindings, digest


# Worker only. A session admits one active turn. Keep only its latest envelope,
# never look up capabilities by a tool name or a model-provided argument.
_active = {}
_used = {}


class Bindings(BaseBindings):
    def receive(self, sid, rid, params):
        """BEFORE_CHAT_REQUEST runs in the Worker, before plugin construction."""
        packet = params.pop("opa_grant", None)
        now = time.time()
        for key, expiry in list(_used.items()):
            if expiry <= now:
                del _used[key]
        for key, body in list(_active.items()):
            if body["deadline"] <= now:
                del _active[key]
        _active.pop(sid, None)
        if not self.remote or not isinstance(packet, list) or len(packet) != 2:
            return
        try:
            body, tag = packet
            if (not sid or not rid or not isinstance(body, dict) or not isinstance(tag, str)
                    or not hmac.compare_digest(tag, self._mac(["grant", body]))
                    or (sid, rid) != (body["sid"], body["rid"]) or (sid, rid) in _used
                    or body["deadline"] <= now or body["request"] != self._request(params)):
                return
            _used[sid, rid] = body["deadline"]
            _active[sid] = body
        except (KeyError, ValueError, TypeError):
            return

    def record_tool(self, grant, call_id, name, arguments):
        """0.2.11 omits the tool name in its permission card. Bind the actual call before it pauses."""
        if not isinstance(call_id, str) or not call_id or name not in grant["tools"]:
            raise PermissionError("unbound tool call")
        sid, rid = grant["sid"], grant["rid"]
        body = [sid, rid, call_id, name, digest(arguments)]
        if self.remote:
            return [body, self._mac(body)]
        with tempfile.NamedTemporaryFile(dir=self.root, mode="w", delete=False) as tmp:
            json.dump([body, self._mac(body)], tmp)
        path = self._tool_path(sid, rid, call_id)
        try:
            # Publish once. A replay with different parameters must never replace a pending card.
            os.link(tmp.name, path)
        except FileExistsError:
            if path.read_bytes() != Path(tmp.name).read_bytes():
                raise PermissionError("conflicting native tool binding")
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def read(self, sid, rid=None):
        try:
            if self.remote:
                body = _active[sid]
            else:
                body, tag = json.loads(self._path(sid).read_bytes())
                if not hmac.compare_digest(tag, self._mac(body)):
                    raise PermissionError("invalid grant")
            if (body["sid"] == sid
                    and (rid is None or rid == body["rid"] or rid == body.get("resumed_from")) and body["deadline"] > time.time()):
                return body
        except (OSError, ValueError, TypeError, KeyError):
            pass
        raise PermissionError("unbound or expired OPA request")
