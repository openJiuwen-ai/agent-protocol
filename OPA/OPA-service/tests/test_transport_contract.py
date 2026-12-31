"""The same contract runs over real HTTPS and WSS sockets and real test mTLS."""

import asyncio
import base64
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import tempfile
import unittest

from aiohttp import ClientError, ClientSession, web

from opa_service.communication import OPATransport, PeerContext, Route
from opa_service.communication.errors import RPCError, Undelivered, application_error
from examples.mock_e2a import MockE2AEntry, make_tool_event
from examples.mock_service import ALICE, BOB, CAROL, MockDirectory, MockOPAService, context_for
from examples.tls_fixtures import TLSFixtures


async def eventually(predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


class Contract:
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.pki = TLSFixtures(cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    async def asyncSetUp(self):
        self.directory = MockDirectory(self.pki)
        self.a = MockOPAService(role='alice', directory=self.directory, protocol=self.protocol,
                               config_overrides={'poll_interval_s': 0.02})
        self.c = MockOPAService(role='carol', directory=self.directory, protocol=self.protocol)
        await self.a.start()
        await self.c.start()
        self.addAsyncCleanup(self.c.stop)
        self.addAsyncCleanup(self.a.stop)

    def deliveries(self, service):
        return [e for e in service.transport.events if e['event'] == 'send_request' and e['method'] == 'opa.deliver']

    async def test_owner_e2a_ack_and_original_rpc_fast_reply(self):
        event = make_tool_event(to=CAROL, text='hello', wait_ms=1000)
        ack = await MockE2AEntry(self.a).handle_tool_event(context=context_for(), event=event)
        self.assertEqual(ack['method'], 'opa.call.ack')
        self.assertEqual(ack['params']['jsonrpc_id'], event['id'])
        self.assertTrue(ack['params']['ok'])
        self.assertEqual(ack['params']['result']['status'], 'answered')
        sent = self.deliveries(self.a)
        self.assertEqual(len(sent), 1)
        self.assertNotEqual(sent[0]['rpc_id'], event['id'])
        self.assertTrue(any(e['event'] == 'send_response' and e['rpc_id'] == sent[0]['rpc_id']
                            for e in self.c.transport.events))
        self.assertEqual(self.deliveries(self.c), [])
        self.assertEqual(self.a.notifications, [])

    async def test_same_gateway_uses_no_network_and_shared_receiver(self):
        result = await self.a.send(to=BOB, text='local', wait_ms=1000)
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(result['receipt']['reply']['from']['agent'], BOB)
        self.assertEqual(len(self.a.tasks), 2)
        self.assertEqual(len(self.a.executions), 1)
        self.assertEqual(self.a.transport._sessions, {})
        self.assertTrue(any(e['event'] == 'local_delivery' for e in self.a.transport.events))

    async def test_short_wait_returns_receipt_then_reverse_reply(self):
        self.c.reply_delay_s = 0.1
        result = await self.a.send(to=CAROL, text='slow', wait_ms=5)
        self.assertEqual(result['status'], 'delivered')
        self.assertNotIn('reply', result['receipt'])
        await eventually(lambda: len(self.a.notifications) == 1)
        self.assertEqual(len(self.deliveries(self.c)), 1)
        await self.a.close_task(ALICE, result['task'])
        self.assertTrue(all(r['status'] == 'completed' for r in self.c.tasks.values()))

    async def test_wait_zero_still_waits_for_admission(self):
        original = self.c.on_incoming
        gate = asyncio.Event()
        async def held(**kwargs):
            await gate.wait()
            return await original(**kwargs)
        self.c.on_incoming = held
        call = asyncio.create_task(self.a.send(to=CAROL, text='admission', wait_ms=0))
        await eventually(lambda: bool(self.c.transport.stats['handlers']))
        self.assertFalse(call.done())
        self.assertEqual(self.c.executions, [])
        gate.set()
        result = await call
        self.assertEqual(result['receipt']['receipt'], 'accepted')

    async def test_confirmation_releases_short_wait_before_owner_decision(self):
        result = await self.a.send(to=CAROL, text='[confirm] approval', wait_ms=1000)
        self.assertEqual(result['receipt']['state']['status'], 'waiting')
        self.assertNotIn('reply', result['receipt'])
        self.assertEqual(self.a.notifications, [])
        self.c.confirm(result['task']['id'])
        await eventually(lambda: len(self.a.notifications) == 1)

    async def test_pure_client_pulls_result_without_listener(self):
        await self.a.stop()
        self.a = MockOPAService(role='alice', directory=self.directory, protocol=self.protocol,
                               listen_enabled=False, config_overrides={'poll_interval_s': 0.01})
        self.addAsyncCleanup(self.a.stop)
        await self.a.start()
        self.assertIsNone(self.a.transport.endpoint)
        self.assertIsNone(self.a.transport._runner)
        result = await self.a.send(to=CAROL, text='pull', wait_ms=0)
        await eventually(lambda: len(self.a.notifications) == 1)
        self.assertTrue(any(e['method'] == 'opa.task.sync' for e in self.a.transport.events))
        await self.a.close_task(ALICE, result['task'])
        self.assertEqual(self.a.transport.poller.count, 0)

    async def test_response_lost_recovers_without_resending_request(self):
        # Establish TLS and validate the peer before measuring the response budget.
        await self.a.transport.ping(route=self.directory.resolve(CAROL))
        self.a.transport.config = replace(self.a.transport.config, rpc_grace_s=0.2)
        self.c.reply_delay_s = 0
        original = self.c.on_incoming
        async def lose_response(**kwargs):
            result = await original(**kwargs)
            await asyncio.sleep(0.6)
            return result
        self.c.on_incoming = lose_response
        result = await self.a.send(to=CAROL, text='lost response', wait_ms=20)
        self.assertEqual(result['status'], 'undelivered')
        self.assertTrue(result['outcome_unknown'])
        await eventually(lambda: len(self.a.notifications) == 1)
        self.assertEqual(len(self.c.executions), 1)
        self.assertEqual(len(self.deliveries(self.a)), 1)

    async def test_push_and_sync_duplicate_notify_once(self):
        result = await self.a.send(to=CAROL, text='dedup', wait_ms=0)
        await eventually(lambda: len(self.a.notifications) == 1)
        route = self.directory.resolve(CAROL)
        page = await self.a.transport.sync_task(route=route, task=result['task'], after_seq=0)
        await self.a.apply_sync_page(local_agent=ALICE, task=result['task'], peer_node=self.c.node, page=page)
        self.assertEqual(len(self.a.notifications), 1)
        self.assertEqual(len(self.c.executions), 1)

    async def test_fast_reply_sync_replay_does_not_notify_twice(self):
        result = await self.a.send(to=CAROL, text='fast', wait_ms=1000)
        page = await self.a.transport.sync_task(route=self.directory.resolve(CAROL), task=result['task'], after_seq=0)
        await self.a.apply_sync_page(local_agent=ALICE, task=result['task'], peer_node=self.c.node, page=page)
        self.assertEqual(self.a.notifications, [])

    async def test_route_refresh_switches_local_to_remote_once(self):
        self.a.routes[CAROL] = Route(self.a.node)
        result = await self.a.send(to=CAROL, text='moved', wait_ms=1000)
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(self.directory.refreshes, 1)
        self.assertEqual(len(self.c.executions), 1)
        self.assertEqual(len(self.deliveries(self.a)), 1)

    async def test_not_here_refresh_is_bounded(self):
        self.c.local_agents.clear()
        result = await self.a.send(to=CAROL, text='gone', wait_ms=0)
        self.assertEqual(result['reason'], 'not_here')
        self.assertEqual(self.directory.refreshes, 1)
        self.assertEqual(len(self.deliveries(self.a)), 2)

    async def test_wrong_certificate_pin_blocks_before_business(self):
        route = replace(self.directory.resolve(CAROL), tls_fingerprint='0' * 64)
        self.a.routes[CAROL] = route
        result = await self.a.send(to=CAROL, text='invalid peer', wait_ms=1000)
        self.assertEqual(result['reason'], 'bad_sender')
        self.assertFalse(result['outcome_unknown'])
        self.assertEqual(self.c.received, {})

    async def test_revoked_identity_rejected_on_reused_connection(self):
        await self.a.send(to=CAROL, text='before', wait_ms=1000)
        self.directory.active_nodes.remove(self.a.node)
        result = await self.a.send(to=CAROL, text='after', wait_ms=1000)
        self.assertEqual(result['status'], 'undelivered')
        self.assertEqual(len(self.c.executions), 1)

    async def test_protocol_mismatch_does_not_send(self):
        route = self.directory.resolve(CAROL)
        self.a.routes[CAROL] = replace(route, endpoint=route.endpoint.replace('https:', 'wss:')
                                      if self.protocol == 'http' else route.endpoint.replace('wss:', 'https:'))
        result = await self.a.send(to=CAROL, text='scheme')
        self.assertEqual(result['reason'], 'unsupported_endpoint')
        self.assertEqual(self.c.received, {})

    async def test_missing_endpoint_is_known_undelivered(self):
        self.a.routes[CAROL] = Route(self.c.node)
        result = await self.a.send(to=CAROL, text='offline')
        self.assertEqual(result['reason'], 'unreachable')
        self.assertFalse(result['outcome_unknown'])

    async def test_concurrent_replies_are_correlated(self):
        original = self.c._execute
        async def ordered(record, request):
            if request['parts'][0]['text'] == 'slow':
                await asyncio.sleep(0.08)
            await original(record, request)
        self.c._execute = ordered
        slow, fast = await asyncio.gather(self.a.send(to=CAROL, text='slow', wait_ms=1000),
                                         self.a.send(to=CAROL, text='fast', wait_ms=1000))
        self.assertIn('slow', slow['receipt']['reply']['parts'][0]['text'])
        self.assertIn('fast', fast['receipt']['reply']['parts'][0]['text'])
        self.assertNotEqual(slow['task'], fast['task'])

    async def test_call_dedup_avoids_second_execution(self):
        first, second = await asyncio.gather(self.a.send(to=CAROL, text='once', call_id='same'),
                                            self.a.send(to=CAROL, text='once', call_id='same'))
        self.assertEqual(first, second)
        self.assertEqual(len(self.c.executions), 1)

    async def test_close_stops_mock_secretary(self):
        self.c.reply_delay_s = 10
        result = await self.a.send(to=CAROL, text='running', wait_ms=0)
        receipt = await self.a.close_task(ALICE, result['task'])
        self.assertEqual(receipt['state']['status'], 'completed')
        await eventually(lambda: not self.c.jobs)
        self.assertEqual(self.a.notifications, [])

    async def test_file_get_is_authorized_and_supports_more_than_one_mib(self):
        data = b'x' * 1_200_000
        ref = self.c.add_file(data, self.a.node)
        result = await self.a.transport.get_file(route=self.directory.resolve(CAROL), ref=ref)
        self.assertEqual(base64.b64decode(result['bytes']), data)
        self.assertEqual(result['sha256'], hashlib.sha256(data).hexdigest())
        self.c.files[ref] = ('someone-else', result)
        with self.assertRaises(Undelivered) as rejected:
            await self.a.transport.get_file(route=self.directory.resolve(CAROL), ref=ref)
        self.assertEqual(rejected.exception.reason, 'not_found')

    async def test_forged_sender_and_mock_signature_rejected(self):
        message = self.a._message(sender=ALICE, recipient=CAROL, task='tsk_test', requester=ALICE,
                                  kind='request', text='forge')
        message['from']['agent'] = CAROL
        message = self.a._sign(message)
        with self.assertRaises(Undelivered) as rejected:
            await self.a.transport.deliver(message=message, route=self.directory.resolve(CAROL))
        self.assertEqual(rejected.exception.reason, 'bad_sender')
        self.assertEqual(self.c.executions, [])

    async def test_unauthorized_task_query_is_not_found(self):
        with self.assertRaises(Undelivered) as rejected:
            await self.a.transport.sync_task(route=self.directory.resolve(CAROL),
                task={'requester_agent': ALICE, 'id': 'nonexistent'}, after_seq=0)
        self.assertEqual(rejected.exception.reason, 'not_found')

    async def test_cancel_wait_preserves_accepted_business_job(self):
        self.c.reply_delay_s = 0.1
        call = asyncio.create_task(self.a.send(to=CAROL, text='cancel', wait_ms=1000))
        await eventually(lambda: bool(self.c.executions))
        call.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await call
        await eventually(lambda: any(r.get('reply') for r in self.c.tasks.values()))
        record = next(iter(self.a.tasks.values()))
        page = await self.a.transport.sync_task(route=self.directory.resolve(CAROL), task=record['task'], after_seq=0)
        self.assertEqual(len(page['messages']), 1)

    async def test_stop_releases_all_transport_resources(self):
        result = await self.a.send(to=CAROL, text='stop', wait_ms=0)
        await self.a.transport.watch_task_sync(local_agent=ALICE, task=result['task'], route=self.directory.resolve(CAROL))
        await self.a.stop()
        await self.c.stop()
        self.assertFalse(any(self.a.transport.stats.values()))
        self.assertFalse(any(self.c.transport.stats.values()))
        self.assertEqual(self.a.transport._sessions, {})

    async def test_transport_restart_can_resume_saved_service_task(self):
        self.c.reply_delay_s = 0.08
        result = await self.a.send(to=CAROL, text='restart', wait_ms=0)
        await self.a.transport.stop()
        await eventually(lambda: any(r.get('reply') for r in self.c.tasks.values()))
        await self.a.transport.start()
        self.directory.publish(self.a)
        await self.a.transport.watch_task_sync(local_agent=ALICE, task=result['task'], route=self.directory.resolve(CAROL))
        await eventually(lambda: len(self.a.notifications) == 1)

    async def test_service_delivery_error_survives_the_wire(self):
        async def reject(**kwargs):
            raise Undelivered("agent_unavailable", retry_after=2)

        self.c.on_incoming = reject
        with self.assertRaises(Undelivered) as error:
            await self.a.transport.deliver(
                message={"kind": "request"}, route=self.directory.resolve(CAROL), wait_ms=0)
        self.assertEqual(error.exception.reason, "agent_unavailable")
        self.assertEqual(error.exception.retry_after, 2)
        self.assertFalse(error.exception.outcome_unknown)

    async def test_wait_window_validation(self):
        for value in (True, -1, 30001, 1.5):
            with self.assertRaises(ValueError):
                await self.a.transport.deliver(message={}, route=Route(self.a.node), wait_ms=value)

    async def test_standard_busy_reason_and_retry_after(self):
        async def busy(**kwargs):
            raise application_error('busy', retryable=True, retry_after=7)
        self.c.on_incoming = busy
        message = self.a._message(sender=ALICE, recipient=CAROL, task='tsk_busy', requester=ALICE,
                                  kind='request', text='busy')
        with self.assertRaises(Undelivered) as rejected:
            await self.a.transport.deliver(message=message, route=self.directory.resolve(CAROL))
        self.assertEqual(rejected.exception.reason, 'busy')
        self.assertEqual(rejected.exception.retry_after, 7)
        self.assertFalse(rejected.exception.outcome_unknown)

    async def test_internal_exception_sanitized(self):
        async def broken(**kwargs):
            raise RuntimeError('private-detail')
        self.c.on_incoming = broken
        result = await self.a.send(to=CAROL, text='error')
        self.assertEqual(result['status'], 'undelivered')
        self.assertNotIn('private-detail', json.dumps(result))

    async def test_bad_rpc_response_id_fails_promptly(self):
        original = self.c.transport._serve_rpc
        async def wrong_id(peer, raw):
            response = await original(peer, raw)
            if json.loads(raw).get('method') == 'opa.deliver':
                response['id'] = 'wrong-id'
            return response
        self.c.transport._serve_rpc = wrong_id
        async with asyncio.timeout(2):
            result = await self.a.send(to=CAROL, text='wrong id', wait_ms=100)
        self.assertEqual(result['status'], 'undelivered')
        self.assertTrue(result['outcome_unknown'])

    async def test_paged_sync_advances_only_after_application_and_drains_terminal_page(self):
        result = await self.a.send(to=CAROL, text='pages', wait_ms=1000)
        ref = result['task']
        for i in range(103):
            self.c._message(sender=CAROL, recipient=ALICE, task=ref['id'], requester=ALICE,
                            kind='update', text=f'progress {i}', state='working')
        self.c._message(sender=CAROL, recipient=ALICE, task=ref['id'], requester=ALICE,
                        kind='close', text='done', state='completed')
        next(iter(self.c.tasks.values()))['status'] = 'completed'
        await self.a.transport.watch_task_sync(local_agent=ALICE, task=ref, route=self.directory.resolve(CAROL))
        await eventually(lambda: self.a.tasks[(ALICE, ALICE, ref['id'])]['after_seq'] == 105)
        await eventually(lambda: self.a.transport.poller.count == 0)
        self.assertEqual(len(self.a.notifications), 103)

    async def test_bad_sync_signature_does_not_advance_cursor(self):
        result = await self.a.send(to=CAROL, text='bad sync', wait_ms=1000)
        ref = result['task']
        forged = self.c._message(sender=CAROL, recipient=ALICE, task=ref['id'], requester=ALICE,
                                 kind='update', text='original', state='working')
        forged['parts'][0]['text'] = 'tampered'
        self.c.outbox[(CAROL, ALICE, ref['id'])][-1] = forged
        await self.a.transport.watch_task_sync(local_agent=ALICE, task=ref, route=self.directory.resolve(CAROL))
        await eventually(lambda: any(e['event'] == 'sync_rejected' for e in self.a.transport.events))
        self.assertEqual(self.a.tasks[(ALICE, ALICE, ref['id'])]['after_seq'], 1)
        self.assertEqual(self.a.notifications, [])

    async def test_inbound_overload_is_explicit_busy(self):
        self.c.transport.config = replace(self.c.transport.config, max_inflight=1)
        self.c.reply_delay_s = 0.15
        first = asyncio.create_task(self.a.send(to=CAROL, text='held', wait_ms=1000))
        await eventually(lambda: bool(self.c.executions))
        second = await self.a.send(to=CAROL, text='overload', wait_ms=1000)
        self.assertEqual(second['reason'], 'busy')
        self.assertEqual((await first)['status'], 'answered')

    async def test_peer_shutdown_releases_waiter(self):
        self.c.reply_delay_s = 10
        call = asyncio.create_task(self.a.send(to=CAROL, text='disconnect', wait_ms=1000))
        await eventually(lambda: bool(self.c.executions))
        await self.c.stop()
        async with asyncio.timeout(2):
            result = await call
        self.assertEqual(result['status'], 'undelivered')
        self.assertTrue(result['outcome_unknown'])

    async def test_certificate_valid_but_unregistered_client_is_rejected(self):
        await self.a.stop()
        client, _ = self.pki.contexts('gateway-unknown')
        self.a.transport.config = replace(self.a.transport.config, client_tls=client)
        await self.a.start()
        result = await self.a.send(to=CAROL, text='unknown peer', wait_ms=1000)
        self.assertEqual(result['reason'], 'bad_sender')
        self.assertFalse(result['outcome_unknown'])
        self.assertEqual(self.c.received, {})

    async def test_local_inbound_limit_matches_remote_behavior(self):
        self.a.transport.config = replace(self.a.transport.config, max_inflight=1)
        self.a.reply_delay_s = 0.1
        first = asyncio.create_task(self.a.send(to=BOB, text='local held', wait_ms=1000))
        await eventually(lambda: bool(self.a.executions))
        second = await self.a.send(to=BOB, text='local busy', wait_ms=1000)
        self.assertEqual(second['reason'], 'busy')
        self.assertEqual((await first)['status'], 'answered')

    async def test_unknown_wire_method_is_standard_jsonrpc_error(self):
        with self.assertRaises(RPCError) as rejected:
            await self.a.transport._request_peer(route=self.directory.resolve(CAROL),
                                                 method='opa.unknown', params={}, timeout_s=1)
        self.assertEqual(rejected.exception.code, -32601)

    async def test_incompatible_version_rejected_before_delivery(self):
        original = self.c.transport._invoke
        async def incompatible(peer, method, params):
            if method == 'opa.ping':
                return {'node': self.c.node, 'versions': ['99.0']}
            return await original(peer, method, params)
        self.c.transport._invoke = incompatible
        result = await self.a.send(to=CAROL, text='version')
        self.assertEqual(result['reason'], 'unsupported_version')
        self.assertFalse(result['outcome_unknown'])
        self.assertEqual(self.c.executions, [])

    async def test_redirect_is_not_followed(self):
        hits = []
        async def redirect(request):
            hits.append('entry')
            raise web.HTTPTemporaryRedirect('/leak')
        async def leak(request):
            hits.append('leak')
            return web.Response()
        app = web.Application()
        app.router.add_route('*', '/opa/peer', redirect)
        app.router.add_route('*', '/leak', leak)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0, ssl_context=self.c.transport.config.server_tls)
        await site.start()
        route = self.directory.resolve(CAROL)
        self.a.routes[CAROL] = replace(route, endpoint=f'{self.a.transport.scheme}://127.0.0.1:{runner.addresses[0][1]}/opa/peer')
        result = await self.a.send(to=CAROL, text='redirect')
        self.assertEqual(result['status'], 'undelivered')
        self.assertEqual(hits, ['entry'])


class HTTPTests(Contract, unittest.IsolatedAsyncioTestCase):
    protocol = 'http'

    async def test_http_wire_validation(self):
        async with ClientSession() as client:
            url, tls = self.c.transport.endpoint, self.a.transport.config.client_tls
            async with client.get(url, ssl=tls) as response:
                self.assertEqual(response.status, 405)
            async with client.post(url, data='text', ssl=tls) as response:
                self.assertEqual(response.status, 415)
            async with client.post(url, data='{', ssl=tls, headers={'Content-Type': 'application/json'}) as response:
                self.assertEqual((await response.json())['error']['code'], -32700)
            async with client.post(url, json={'jsonrpc': '2.0', 'method': 'opa.deliver'}, ssl=tls) as response:
                self.assertEqual(response.status, 204)
        self.assertEqual(self.c.received, {})

    async def test_no_client_certificate_cannot_access_peer(self):
        import ssl
        tls = ssl.create_default_context(cafile=str(self.pki.directory / 'ca.pem'))
        async with ClientSession() as client:
            with self.assertRaises(ClientError):
                async with client.post(self.c.transport.endpoint, json={}, ssl=tls):
                    self.fail('mTLS accepted a client without a certificate')
        self.assertEqual(self.c.received, {})

    async def test_connection_pool_reused(self):
        sockets = []
        original = self.c.transport._authenticate_request
        async def capture(request):
            sockets.append(request.transport)
            return await original(request)
        self.c.transport._authenticate_request = capture
        await self.a.send(to=CAROL, text='one')
        await self.a.send(to=CAROL, text='two')
        self.assertGreaterEqual(len(sockets), 3)  # Version ping and two deliveries.
        self.assertEqual(len({id(s) for s in sockets}), 1)


class WebSocketTests(Contract, unittest.IsolatedAsyncioTestCase):
    protocol = 'websocket'

    async def test_one_dial_for_concurrent_requests(self):
        results = await asyncio.gather(*(self.a.send(to=CAROL, text=f'parallel {i}') for i in range(5)))
        self.assertTrue(all(r['status'] == 'answered' for r in results))
        self.assertEqual(len(self.a.transport._connections), 1)
        connection = next(iter(self.a.transport._connections.values()))
        self.assertEqual(connection.pending, {})

    async def test_reconnected_socket_checks_version_before_delivery(self):
        await self.a.send(to=CAROL, text="before reconnect")
        route = self.directory.resolve(CAROL)
        await self.a.transport._connections[route].close()
        original = self.c.transport._invoke

        async def incompatible(peer, method, params):
            if method == "opa.ping":
                return {"node": self.c.node, "versions": ["99.0"]}
            return await original(peer, method, params)

        self.c.transport._invoke = incompatible
        deliveries = len(self.deliveries(self.a))
        with self.assertRaises(Undelivered) as error:
            await self.a.transport.deliver(message={"kind": "request"}, route=route, wait_ms=0)
        self.assertEqual(error.exception.reason, "unsupported_version")
        self.assertFalse(error.exception.outcome_unknown)
        self.assertEqual(len(self.deliveries(self.a)), deliveries)

    async def test_slow_handler_does_not_block_other_rpc(self):
        self.c.reply_delay_s = 0.2
        slow = asyncio.create_task(self.a.send(to=CAROL, text='long', wait_ms=1000))
        await eventually(lambda: bool(self.c.executions))
        async with asyncio.timeout(0.15):
            info = await self.a.transport.ping(route=self.directory.resolve(CAROL))
        self.assertEqual(info['node'], self.c.node)
        self.assertFalse(slow.done())
        await slow


class AbstractionTests(unittest.TestCase):
    def test_base_cannot_be_instantiated(self):
        with self.assertRaises(TypeError):
            OPATransport(config=None, handler=None)
