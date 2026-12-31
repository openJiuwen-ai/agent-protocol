import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from opa_service import Context
from opa_gateway_plugins.hook import OPAHook


def event(i):
    return dict(event_type="chat.client_tool_request", source="client_tool_interrupt",
                request_id="req", interrupt_id=str(i), tool_name="opa_find",
                arguments=dict(intent=str(i)), client_tool={})


class HookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = Context("e2a", "a/main@example.org", "connection", "chat", "owner")
        self.source = SimpleNamespace(target=object(), session_id="chat")
        self.resume, self.dispatch = AsyncMock(), AsyncMock()
        self.hook = OPAHook(SimpleNamespace(dispatch=self.dispatch), self.resume)
        self.hook.bind(self.source, self.ctx)

    async def test_missing_isolation_provider_fails_closed(self):
        from opa_gateway_plugins.gateway import GatewayBridge
        bridge = object.__new__(GatewayBridge)
        bridge.verify_isolation = None
        with self.assertRaisesRegex(PermissionError, "isolation provider"):
            await bridge._require_isolation(self.ctx, "session", "workspace")

    def test_app_role_requires_host_confirmation(self):
        from opa_gateway_plugins.gateway import GatewayBridge
        payload = dict(execution_profile="app_role", npc_session=True, persist_session=False,
                       moa_enabled=False, projectDir="", prewarm_hit=False)
        GatewayBridge._check_role_created(payload)
        for key in payload:
            with self.subTest(missing=key), self.assertRaises(PermissionError):
                GatewayBridge._check_role_created({k: v for k, v in payload.items() if k != key})
        for key, value in dict(execution_profile="default", persist_session=True, projectDir="private",
                               session_equipment={"tools": ["shell"]}, moa_enabled=True, prewarm_hit=True).items():
            with self.subTest(changed=key), self.assertRaises(PermissionError):
                GatewayBridge._check_role_created(dict(payload, **{key: value}))

    async def test_app_role_rechecks_relation_and_target(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from opa_gateway_plugins.gateway import GatewayBridge

        ctx = replace(self.ctx, role="secretary", profile_id="desk")
        bridge = object.__new__(GatewayBridge)
        bridge._check = Mock(return_value=("target", "connection"))
        bridge._target_id = lambda t: t
        bridge._workspace = lambda agent, sid: "workspace"
        bridge.confirm = False
        bridge.service = Mock(profiles={ctx.agent: {"desk": {"app_role": True}}})
        key = [ctx.agent, ctx.session]
        record = dict(session="native", workspace="workspace", profile_id="desk",
                      target="target", execution_profile="app_role")
        db = bridge.service.db
        db.get.side_effect = lambda category, k: record if category == "native" else key
        await bridge._require_isolation(ctx, "native", "workspace")
        for field in record:
            old = record[field]
            record[field] = "other"
            with self.subTest(field=field), self.assertRaises(PermissionError):
                await bridge._require_isolation(ctx, "native", "workspace")
            record[field] = old
        key[1] = "unrelated"
        with self.assertRaises(PermissionError):
            await bridge._require_isolation(ctx, "native", "workspace")
        bridge.service._round.side_effect = PermissionError("expired claim")
        with self.assertRaisesRegex(PermissionError, "expired claim"):
            await bridge._require_isolation(ctx, None, "workspace")

    def test_no_owner_access_to_secretary(self):
        from unittest.mock import Mock
        from opa_gateway_plugins.native_gateway.runtime import OPARuntime
        runtime = OPARuntime({})
        runtime.bridge = object()
        runtime.service = Mock()
        runtime.service.db.get.side_effect = lambda _, sid: sid == "reserved"
        for sid, params in (("reserved", {}), (None, {"session_id": "reserved"}),
                            ("main", {"sessionIds": ["main", "reserved"]})):
            self.assertTrue(runtime.restricted(SimpleNamespace(session_id=sid, params=params)))
        self.assertFalse(runtime.restricted(SimpleNamespace(session_id="main", params={})))

    async def test_multiple_permission_cards_keep_their_identity(self):
        from opa_gateway_plugins.gateway import GatewayBridge
        bridge = object.__new__(GatewayBridge)
        bridge._check = lambda ctx: True
        bridge.service = SimpleNamespace(dispatch=AsyncMock(return_value={"approved": True}))
        questions = [dict(card_id=key, question="Read?", options=[{"value": "allow_once"}, {"value": "reject"}])
                     for key in ("card2", "card1")]
        event = dict(request_id="request", interrupt_id="interrupt", questions=questions)
        result = await bridge._permission(self.ctx, event, set())
        self.assertEqual([a["card_id"] for a in result["answers"]], ["card2", "card1"])
        self.assertEqual(result["interrupt_id"], "interrupt")
        self.assertEqual(result["request_id"], "request")
        with self.assertRaises(PermissionError):
            await bridge._permission(self.ctx, dict(event, questions=questions[:1] * 2), set())
        bridge.service.dispatch.assert_awaited_once()

    async def test_login_without_an_e2a_session(self):
        hook = OPAHook(SimpleNamespace(dispatch=self.dispatch), self.resume)
        identity = {"agent_id": self.ctx.agent, "owner": "a@example.org"}
        self.dispatch.return_value = identity
        self.assertEqual(await hook.login("web-1", username="a", password="demo"), identity)
        self.dispatch.assert_awaited_once_with(
            {"type": "login", "credentials": {"username": "a", "password": "demo"}},
            Context("login", connection="web-1"),
        )
        self.assertFalse(hook.sessions)
        self.resume.assert_not_awaited()

    async def test_batch_answers_once_in_original_order(self):
        async def run(request, context):
            i = request["arguments"]["intent"]
            self.assertEqual(context.agent, self.ctx.agent)
            if i == "1":
                await asyncio.sleep(0.01)
            return [i]
        self.dispatch.side_effect = run
        events = [event(1), event(2)]
        await self.hook.complete(self.ctx.agent, self.source, events)
        with self.assertRaises(ValueError):
            await self.hook.complete(self.ctx.agent, self.source, events)
        self.resume.assert_awaited_once()
        source, ctx, params = self.resume.await_args.args
        self.assertIs(source, self.source)
        self.assertEqual(ctx, self.ctx)
        self.assertEqual([a["interrupt_id"] for a in params["answers"]], ["1", "2"])
        for answer in params["answers"]:
            self.assertEqual(json.loads(answer["result"]["content"][0]["text"]), [answer["interrupt_id"]])

    async def test_only_public_tool_failures_reach_the_caller(self):
        from opa_service.core.runtime import ToolDenied

        self.dispatch.side_effect = [ToolDenied("not_found"), ToolDenied("task_closed"), PermissionError("private")]
        await self.hook.complete(self.ctx.agent, self.source, [event(1), event(2), event(3)])
        answers = self.resume.await_args.args[2]["answers"]
        self.assertTrue(all(answer["result"]["is_error"] for answer in answers))
        self.assertEqual([json.loads(a["result"]["content"][0]["text"])["reason"] for a in answers],
                         ["not_found", "task_closed", "tool_rejected"])

    async def test_reject_unknown_source_and_mixed_batch(self):
        with self.assertRaises(PermissionError):
            await self.hook.complete(self.ctx.agent, SimpleNamespace(target=None, session_id="chat"), [event(1)])
        with self.assertRaises(ValueError):
            await self.hook.complete(self.ctx.agent, self.source, [event(1), dict(event(2), tool_name="shell")])
        self.dispatch.assert_not_awaited()

    async def test_session_replacement_prevents_resume(self):
        async def run(*args):
            self.hook.unbind(self.ctx)
            return []
        self.dispatch.side_effect = run
        with self.assertRaises(PermissionError):
            await self.hook.complete(self.ctx.agent, self.source, [event(1)])
        self.resume.assert_not_awaited()
