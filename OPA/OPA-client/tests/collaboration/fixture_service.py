"""In-process contract peer for synthetic data only. No network, directory or signing."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

from opa_gateway_plugins.collaboration import contracts as c
from opa_tool_common.collaboration.contract_adapter import text_parts

HERE = Path(__file__).parent
EXAMPLES = json.loads((HERE / "examples.json").read_bytes())
LOAN, TEST = list(EXAMPLES["service_config"]["policy_refs"]["sunlan-work"])
QUESTIONS = ("信贷咨询时间？", "测试时间？", "再次确认信贷时间？")
CARDS = [dict(EXAMPLES["tools"][0]["result"]["cards"][0], name=card, display_name=label,
              description=label) for card, label in [(LOAN, "信贷咨询"), (TEST, "测试排期")]]
A = "hdlinyue/linyue-work@bank.example"
B = "hdsunlan/sunlan-work@bank.example"
OTHER = "other/other-work@bank.example"
IDS = {LOAN: "reg_01", TEST: "reg_02"}


def directory(config):
    # Constructed on the Gateway only. Worker shutdown imports these fixtures
    # for constants and must not require Service dependencies.
    from opa_gateway_plugins.collaboration.core_adapter.directory import Directory

    records = []
    for short, address, prefix in [("sunlan-work", B, ""), ("linyue-work", A, "林悦"), ("other-work", OTHER, "其他")]:
        records.append(dict(agent=short, address=address, username=address.split("/")[0],
                            cards=[dict(c, name=prefix+c["name"], profile_id=IDS[c["name"]]) for c in CARDS]))
    return Directory(config, records)


NODES = {}


def now():
    return datetime.now(timezone.utc)


def settings(root, user, agent):
    config = dict(EXAMPLES["service_config"], state_directory=str(root / agent))
    return dict(enabled=True, mode="collaboration", adapter="extensions_v2",
                owner=dict(mode="authenticated", identity_mapping={user: user}), agent=agent,
                service_factory="fixture_service:Peer", verify_isolation="fixture_service:synthetic",
                policy_file=str(HERE.parents[1] / "tests/collaboration/fixtures/secretary.yaml"), service_config=config)


def synthetic(binding, root, guard):
    return root.is_dir() and binding.policy_ref == guard.policy.policy_ref


class Peer:
    def __init__(self, *, config, session_runtime, notifier=None):
        self.directory = directory(config)
        self.runtime = session_runtime
        self.calls, self.sessions, self.incoming = [], [], []
        self.confirmations = []
        self.replies, self.tasks, self.relations = {}, {}, {}
        self.active = None
        self.version = 1

    async def start(self):
        pass

    async def stop(self):
        pass

    async def dispatch(self, req, ctx):
        if isinstance(req, c.LoginRequest):
            assert isinstance(ctx, c.LoginContext) and req.password == "test-only"
            self.principal = c.Principal(org="bank.example", username=req.username,
                                         user_revision="rev1", agent=req.agents[0])
            return c.LoginResult(binding_ref="bind-" + req.username, agents=req.agents,
                                 session_expires_at=now() + timedelta(hours=1))
        if isinstance(req, c.ConnectionEvent):
            if req.event in ("ready", "replaced"):
                assert isinstance(ctx.source, c.E2ASource)
                self.active = c.ActiveConnection(binding_ref=ctx.binding_ref, source=ctx.source,
                                                 principal=self.principal)
                NODES[self.principal.agent] = self
                self.version += 1
            elif req.event in ("disconnected", "cancel_pending"):
                self.active = None
                self.version += 1
            return c.ConnectionResult(status="snapshot" if req.event == "get_state" else "applied",
                      state="active" if self.active else "pending", state_version=self.version,
                      active=(self.active,) if self.active else ())
        assert isinstance(req, c.ToolRequest) and isinstance(ctx, c.ToolContext)
        assert ctx.connection == self.active and ctx.call_id not in {x.call_id for _, x in self.calls}
        if req.tool_name == "opa_notify":
            # This synthetic peer stands in for an approving owner in session-lifecycle tests.
            assert ctx.turn and req.arguments["type"] == "confirm"
            self.confirmations.append((req.arguments["outbound"], ctx))
            return c.ToolResult(payload=dict(interaction_id="cfm_" + ctx.call_id, approved=True))
        self.calls.append((req, ctx))
        args = req.arguments
        if req.tool_name == "opa_find":
            assert args["exact_match"] == "hdsunlan"
            return c.ToolResult(payload=self.directory.result("opa_find", [
                dict(agent_id=B, profile_id=p) for p in IDS.values()]))
        if req.tool_name == "opa_reply":
            assert ctx.turn and ctx.role == "secretary" and ctx.turn.message_id not in self.replies
            self.replies[ctx.turn.message_id] = (ctx.turn.task, text_parts(args["content"])[0])
            return c.ToolResult(payload=dict(receipt="accepted", task_state="completed"))
        if req.tool_name == "opa_task":
            return c.ToolResult(payload=self.tasks[args["task"]])
        assert req.tool_name == "opa_send" and ctx.role == "owner" and not ctx.turn
        peer = NODES[self.directory.reverse[args["to"]]]
        card = self.directory.card(args["to"], args["profile_id"])["name"]
        key = (ctx.session_id, args["to"], card)
        cnv, expires = self.relations.setdefault(key, ("cnv_" + str(len(self.relations) + 1),
                                                        now() + timedelta(hours=1)))
        n = len(peer.incoming) + 1
        task, mid, turn = "tsk_" + str(n), "msg_" + str(n), "turn-" + str(n)
        policy = await peer.runtime.current_policy(principal=peer.principal, card_name=card)
        binding = c.ConversationBinding(principal=peer.principal, conversation_id=cnv,
                                        card_name=card, policy_ref=policy.policy_ref)
        guard = c.ExecutionGuard(connection=peer.active, policy=policy, conversation_expires_at=expires)
        msg = deepcopy(EXAMPLES["local"]["verified_request"]["message"])
        msg.update(id=mid, task=task, conversation_id=cnv, cardName=card,
                   parts=[dict(type="text", text=t) for t in text_parts(args["parts"])],
                   task_deadline=expires.isoformat(), valid_until=expires.isoformat())
        verified = c.VerifiedRequest(origin="owner", message=msg)
        session = await peer.runtime.open_secretary(binding, verified, guard=guard)
        peer.sessions.append(session.session)
        peer.incoming.append((session, verified, guard, binding))
        handle = await peer.runtime.submit_turn(session, verified, turn_id=turn, guard=guard)
        state = await handle.wait_finished()
        assert state == await peer.runtime.inspect_turn(session, turn_id=turn, message_id=mid) == "ended", state
        base = dict(task=task, to=args["to"], profile_id=args["profile_id"])
        if mid not in peer.replies:
            return c.ToolResult(payload=dict(base, status="pending", phase="working"))
        original, text = peer.replies[mid]
        assert original == task
        reply = dict(kind="reply", parts=[dict(type="text", text=text)])
        self.tasks[task] = dict(base, conversation_state="open", state="completed", next_cursor=1,
                                messages=[dict(peer_seq=1, message=dict(reply, id="msg_r" + str(n), reply_to=mid))],
                                more=False, terminal=True)
        return c.ToolResult(payload=dict(base, status="replied", reply=reply))


class Web:
    def __init__(self, user):
        self.peer = SimpleNamespace(verified_user_id=user, _jiuwen_ws_id="web-" + user, closed=False)
        self.methods = {}
        self.clients = ()

    def ws_by_id(self, key):
        return self.peer if key == self.peer._jiuwen_ws_id else None

    def register_method(self, name, handler, *, local_only):
        assert local_only
        self.methods[name] = handler

    async def send_response(self, ws, rid, **kwargs):
        self.result = kwargs

    async def login(self):
        await self.methods["opa.login"](self.peer, "login", dict(username=self.peer.verified_user_id,
                                             password="test-only"), None)
        assert self.result.get("ok"), self.result
