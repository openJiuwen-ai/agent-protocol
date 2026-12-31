"""Memory-only Service fixture. Real TLS; MOCK signatures, directory and execution.

No real AgentServer, registry, JCS/Ed25519, database or owner UI is used here.
Accepted background jobs belong to this Service, not an HTTP/WS request task.
"""

import asyncio
import base64
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from uuid import uuid4

from opa_service.communication import (HttpOPATransport, OPATransportConfig, PeerContext, Route,
                      WebSocketOPATransport)
from opa_service.communication.errors import NotHere, Undelivered, application_error

ALICE = 'alice/jiuwen@example.test'
BOB = 'bob/jiuwen@example.test'
CAROL = 'carol/jiuwen@example.test'


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


@dataclass(frozen=True)
class ToolContext:
    agent: str
    owner: str
    instance: str
    session: str


def context_for(role='alice', session=None):
    return ToolContext(f'{role}/jiuwen@example.test', f'{role}@example.test',
                       f'{role}-instance', session or f'{role}-session-001')


class MockDirectory:
    def __init__(self, pki):
        self.pki = pki
        self.agent_nodes = {ALICE: 'gateway-alice', BOB: 'gateway-alice', CAROL: 'gateway-carol'}
        self.active_nodes = {'gateway-alice', 'gateway-carol'}
        self.routes = {}
        self.refreshes = 0

    def publish(self, service):
        route = Route(service.node, service.transport.endpoint, self.pki.fingerprints[service.node])
        for agent in service.local_agents:
            self.routes[agent] = route

    def resolve(self, agent, *, fresh=False):
        if fresh:
            self.refreshes += 1
        return self.routes.get(agent, Route(self.agent_nodes.get(agent, 'unknown')))


class MockOPAService:
    def __init__(self, *, role, directory, protocol='http', port=0, listen_enabled=True,
                 reply_delay_s=0.01, config_overrides=None):
        self.role, self.directory, self.protocol = role, directory, protocol
        self.node = f'gateway-{role}'
        self.local_agent = ALICE if role == 'alice' else CAROL
        self.local_agents = {ALICE, BOB} if role == 'alice' else {CAROL}
        client, server = directory.pki.contexts(self.node)
        config = OPATransportConfig(node=self.node, client_tls=client, server_tls=server,
                                    port=port, listen_enabled=listen_enabled,
                                    **(config_overrides or {}))
        cls = {'http': HttpOPATransport, 'websocket': WebSocketOPATransport}[protocol]
        self.transport = cls(config=config, handler=self)
        self.reply_delay_s = reply_delay_s
        self.routes, self.tasks, self.outbox, self.received, self.calls = {}, {}, {}, {}, {}
        self.notifications, self.executions, self.audit = [], [], []
        self.jobs, self.sequence, self.files = set(), {}, {}
        self.running = False

    async def start(self):
        self.running = True
        await self.transport.start()
        self.directory.publish(self)

    async def stop(self):
        self.running = False
        await self.transport.stop()
        jobs = list(self.jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def authenticate_peer(self, *, tls_fingerprint):
        for node, fingerprint in self.directory.pki.fingerprints.items():
            if fingerprint == tls_fingerprint and node in self.directory.active_nodes:
                return node
        raise application_error('bad_sender')

    def _sign(self, message):
        unsigned = {k: v for k, v in message.items() if k != 'sig'}
        # Deliberately a fixture digest, NOT a cryptographic signature or JCS.
        value = hashlib.sha256((canonical(unsigned) + '|mock:' + self.node).encode()).hexdigest()
        return {**unsigned, 'sig': {'kid': self.node + '#mock', 'alg': 'MOCK-SHA256', 'value': value}}

    def _message(self, *, sender, recipient, task, kind, text, requester, reply_to=None, state=None):
        key = sender, requester, task
        self.sequence[key] = self.sequence.get(key, 0) + 1
        now = datetime.now(timezone.utc)
        message = {'opa': '1.0', 'id': 'msg_' + uuid4().hex, 'task': task,
                   'seq': self.sequence[key], 'kind': kind,
                   'from': {'agent': sender, 'owner': sender.split('/')[0] + '@example.test'},
                   'to': recipient, 'parts': [{'type': 'text', 'text': text}],
                   'created_at': now.isoformat(), 'valid_until': (now + timedelta(days=1)).isoformat()}
        if reply_to:
            message['reply_to'] = reply_to
        if state:
            message['state'] = {'status': state}
        message = self._sign(message)
        self.outbox.setdefault(key, []).append(deepcopy(message))
        self.audit.append(('out', message['id']))
        return message

    def _verify(self, source, message):
        try:
            sender = message['from']['agent']
            if message['opa'] != '1.0':
                raise application_error('unsupported_version')
            if self.directory.agent_nodes.get(sender) != source.node:
                raise application_error('bad_sender')
            if message['to'] not in self.local_agents:
                raise application_error('not_here', retryable=True)
            if message['kind'] not in {'request', 'reply', 'update', 'close', 'event'}:
                raise ValueError()
            if type(message['seq']) is not int or message['seq'] < 1:
                raise ValueError()
            if any(not isinstance(message[k], str) or not message[k] for k in ('id', 'task')):
                raise ValueError()
            if not message['parts'] or any(p.get('type') != 'text' or not isinstance(p.get('text'), str)
                                           for p in message['parts']):
                raise ValueError()
            unsigned = {k: v for k, v in message.items() if k != 'sig'}
            digest = hashlib.sha256((canonical(unsigned) + '|mock:' + source.node).encode()).hexdigest()
            if message['sig'] != {'kid': source.node + '#mock', 'alg': 'MOCK-SHA256', 'value': digest}:
                raise application_error('bad_signature')
            if datetime.fromisoformat(message['valid_until']) <= datetime.now(timezone.utc):
                raise application_error('expired')
        except (KeyError, TypeError, ValueError):
            raise application_error('invalid_message') from None

    async def on_incoming(self, *, source, message, wait_ms, mode='deliver'):
        self._verify(source, message)
        local, sender = message['to'], message['from']['agent']
        seen = (local, source.node, message['id'])
        mark = canonical(message)
        if seen in self.received:
            if self.received[seen] != mark:
                raise application_error('invalid_message', 'Conflicting message id')
            return {'receipt': 'duplicate'}
        kind = message['kind']
        if kind == 'request':
            key = local, sender, message['task']
            if key in self.tasks:
                raise application_error('invalid_message', 'Mock supports one request round per task')
            future = asyncio.get_running_loop().create_future()
            record = {'local': local, 'peer': sender, 'peer_node': source.node, 'role': 'receiver',
                      'task': {'requester_agent': sender, 'id': message['task']}, 'status': 'working',
                      'after_seq': message['seq'], 'release': future, 'reply': None,
                      'quick_pending': wait_ms > 0, 'confirmed': asyncio.Event()}
            self.tasks[key] = record
            self.received[seen] = mark
            self.audit.append(('in', message['id']))
            # Commit mock acceptance before returning; the job survives request cancellation.
            job = asyncio.create_task(self._execute(record, deepcopy(message)), name='mock-secretary')
            record['job'] = job
            self.jobs.add(job)
            job.add_done_callback(self._job_done)
            try:
                if wait_ms:
                    try:
                        await asyncio.wait_for(asyncio.shield(future), wait_ms / 1000)
                    except TimeoutError:
                        pass
                receipt = {'receipt': 'accepted', 'state': {'status': record['status']}}
                if record['reply'] is not None and wait_ms:
                    receipt['reply'] = deepcopy(record['reply'])
                return receipt
            finally:
                record['quick_pending'] = False
        # Requester-side incoming result or either side receiving a close.
        candidates = [(k, r) for k, r in self.tasks.items()
                      if k[0] == local and k[2] == message['task'] and r['peer'] == sender]
        if len(candidates) != 1:
            raise application_error('not_found')
        key, record = candidates[0]
        if record['peer_node'] != source.node:
            raise application_error('bad_sender')
        if kind in {'reply', 'update'} and record['role'] != 'requester':
            raise application_error('invalid_message')
        if record['role'] == 'requester' and kind == 'reply' and message.get('reply_to') != record['request_id']:
            raise application_error('invalid_message', 'Reply does not match request')
        self.received[seen] = mark
        self.audit.append(('in', message['id']))
        record['after_seq'] = max(record['after_seq'], message['seq'])
        record['status'] = message.get('state', {}).get('status', record['status'])
        if kind == 'close':
            record['status'] = 'completed'
            if record.get('job'):
                record['job'].cancel()
            if record.get('release') and not record['release'].done():
                record['release'].set_result(None)
        elif record['role'] == 'requester' and mode != 'quick_reply':
            self.notifications.append(deepcopy(message))  # Mock follow_up, not a real AgentServer send.
        return {'receipt': 'accepted', 'state': {'status': record['status']}}

    def _job_done(self, task):
        self.jobs.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.audit.append(('mock_job_error', type(task.exception()).__name__))

    async def _execute(self, record, request):
        text = '\n'.join(p['text'] for p in request['parts'])
        self.executions.append(request['id'])
        if '[confirm]' in text:
            record['status'] = 'waiting'
            record['release'].set_result(None)
            await record['confirmed'].wait()
        await asyncio.sleep(self.reply_delay_s)
        if record['status'] == 'completed':
            return
        record['status'] = 'answered'
        reply = self._message(sender=record['local'], recipient=record['peer'],
                              task=request['task'], requester=record['task']['requester_agent'],
                              kind='reply', text=f"{record['local'].split('/')[0].title()} 已收到：{text}",
                              reply_to=request['id'], state='answered')
        record['reply'] = reply
        if not record['release'].done():
            record['release'].set_result(reply)
        if not record['quick_pending']:
            try:
                await self.transport.deliver(message=reply, route=self.directory.resolve(record['peer']), wait_ms=0)
            except Undelivered:
                pass  # Original is retained for task.sync; never recreate/re-sign it.

    def confirm(self, task_id):
        for (_, _, tid), record in self.tasks.items():
            if tid == task_id and record['role'] == 'receiver':
                record['confirmed'].set()

    async def execute_tool(self, *, context, tool, arguments, call_id):
        expected = context_for(context.agent.split('/')[0])
        if (context.agent not in self.local_agents or context.owner != expected.owner
                or context.instance != expected.instance
                or context.session not in {expected.session, expected.session.replace('001', '002')}):
            raise application_error('not_permitted')
        if tool == 'opa_close':
            return await self.close_task(context.agent, arguments['task'])
        if tool != 'opa_send':
            raise application_error('invalid_message', 'Mock supports opa_send and opa_close')
        return await self.send(sender=context.agent, to=arguments['to'], text=arguments['text'],
                               wait_ms=arguments.get('wait_ms', 15000), call_id=call_id, session=context.session)

    async def send(self, *, sender=None, to, text, wait_ms=15000, call_id=None, session='owner'):
        sender = sender or self.local_agent
        if sender not in self.local_agents or not isinstance(text, str):
            raise application_error('not_permitted')
        cache_key = sender, session, call_id or uuid4().hex
        mark = canonical({'to': to, 'text': text, 'wait_ms': wait_ms})
        if cache_key not in self.calls:
            self.calls[cache_key] = {'mark': mark, 'lock': asyncio.Lock(), 'result': None}
        cached = self.calls[cache_key]
        if cached['mark'] != mark:
            raise application_error('invalid_message', 'call_id conflict')
        async with cached['lock']:
            if cached['result'] is not None:
                return deepcopy(cached['result'])
            task_id = 'tsk_' + uuid4().hex
            ref = {'requester_agent': sender, 'id': task_id}
            route = self.routes.get(to) or self.directory.resolve(to)
            message = self._message(sender=sender, recipient=to, task=task_id, requester=sender,
                                    kind='request', text=text)
            record = {'local': sender, 'peer': to, 'peer_node': route.node, 'role': 'requester',
                      'task': ref, 'status': 'submitted', 'after_seq': 0, 'request_id': message['id']}
            self.tasks[(sender, sender, task_id)] = record
            try:
                for attempt in range(2):
                    try:
                        receipt = await self.transport.deliver(message=message, route=route, wait_ms=wait_ms)
                        break
                    except NotHere:
                        if attempt:
                            raise
                        route = self.directory.resolve(to, fresh=True)
                        self.routes[to] = route
                        record['peer_node'] = route.node
                if 'reply' in receipt:
                    await self.on_incoming(source=PeerContext(route.node, self.protocol),
                                           message=receipt['reply'], wait_ms=0, mode='quick_reply')
                    result = {'status': 'answered', 'task': ref, 'receipt': receipt}
                else:
                    record['status'] = receipt.get('state', {}).get('status', record['status'])
                    if self.transport.endpoint is None:
                        await self.transport.watch_task_sync(local_agent=sender, task=ref, route=route)
                    result = {'status': 'delivered', 'task': ref, 'receipt': receipt}
            except asyncio.CancelledError:
                cached['result'] = {'status': 'undelivered', 'task': ref, 'reason': 'canceled_wait',
                                    'outcome_unknown': True}
                if self.transport._running:
                    await self.transport.watch_task_sync(local_agent=sender, task=ref, route=route)
                raise
            except Undelivered as exc:
                if exc.outcome_unknown:
                    await self.transport.watch_task_sync(local_agent=sender, task=ref, route=route)
                result = {'status': 'undelivered', 'task': ref, 'reason': exc.reason,
                          'outcome_unknown': exc.outcome_unknown}
            cached['result'] = deepcopy(result)
            return result

    async def close_task(self, local_agent, task):
        record = self.tasks[(local_agent, task['requester_agent'], task['id'])]
        message = self._message(sender=local_agent, recipient=record['peer'], task=task['id'],
                                requester=task['requester_agent'], kind='close', text='关闭任务', state='completed')
        record['status'] = 'completed'
        try:
            return await self.transport.deliver(message=message, route=self.directory.resolve(record['peer']), wait_ms=0)
        finally:
            await self.transport.unwatch_task_sync(local_agent=local_agent, task=task, peer_node=record['peer_node'])

    async def handle_task_sync(self, *, peer_node, task, after_seq):
        records = [r for (_, requester, tid), r in self.tasks.items()
                   if requester == task['requester_agent'] and tid == task['id'] and r['peer_node'] == peer_node]
        records.sort(key=lambda r: r['role'] != 'receiver')
        if not records:
            raise application_error('not_found')
        record = records[0]
        messages = self.outbox.get((record['local'], task['requester_agent'], task['id']), [])
        remaining = [m for m in messages if m['seq'] > after_seq]
        return {'messages': deepcopy(remaining[:100]), 'more': len(remaining) > 100,
                'state': {'status': record['status']}}

    async def get_sync_progress(self, *, local_agent, task, peer_node):
        record = self.tasks[(local_agent, task['requester_agent'], task['id'])]
        if record['peer_node'] != peer_node:
            raise application_error('bad_sender')
        return {'after_seq': record['after_seq'], 'terminal': record['status'] in {'completed', 'failed', 'canceled'}}

    async def apply_sync_page(self, *, local_agent, task, peer_node, page):
        record = self.tasks[(local_agent, task['requester_agent'], task['id'])]
        if record['peer_node'] != peer_node:
            raise application_error('bad_sender')
        previous = -1
        for message in page['messages']:
            if (message.get('to') != local_agent or message.get('task') != task['id']
                    or type(message.get('seq')) is not int or message['seq'] <= previous):
                raise application_error('invalid_message')
            previous = message['seq']
            await self.on_incoming(source=PeerContext(peer_node, self.protocol), message=message, wait_ms=0, mode='sync')
        # Never downgrade an already applied reply/close because a racing page has an older snapshot.
        if not page['more'] and page.get('state', {}).get('status') in {'completed', 'failed', 'canceled'}:
            record['status'] = page['state']['status']
        return await self.get_sync_progress(local_agent=local_agent, task=task, peer_node=peer_node)

    def add_file(self, data: bytes, allowed_node: str):
        ref = f'opa-file://{self.node}/{uuid4().hex}'
        self.files[ref] = (allowed_node, {'name': 'fixture.txt', 'mime': 'text/plain', 'size': len(data),
            'sha256': hashlib.sha256(data).hexdigest(), 'bytes': base64.b64encode(data).decode()})
        return ref

    async def handle_file_get(self, *, peer_node, ref):
        item = self.files.get(ref)
        if item is None or item[0] != peer_node:
            raise application_error('not_found')
        return deepcopy(item[1])
