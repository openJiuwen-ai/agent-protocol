"""Manual opa.call / opa.call.ack fixture; never contacts an AgentServer."""

from opa_service.communication.errors import OPAError, RPCError


def make_tool_event(*, to, text, call_id='call-001', session='alice-session-001', wait_ms=15000):
    return {'event_type': 'opa.call', 'jsonrpc': '2.0', 'id': call_id, 'method': 'opa.call',
            'params': {'session': session, 'tool': 'opa_send',
                       'args': {'to': to, 'text': text, 'wait_ms': wait_ms}}}


class MockE2AEntry:
    def __init__(self, service):
        self.service = service

    async def handle_tool_event(self, *, context, event):
        if (event.get('event_type') != 'opa.call' or event.get('method') != 'opa.call'
                or event.get('jsonrpc') != '2.0' or not isinstance(event.get('id'), str)
                or event.get('params', {}).get('session') != context.session):
            raise ValueError('Expected opa.call with matching trusted source session')
        params = {'jsonrpc_id': event['id'], 'call_id': event['id'], 'session': context.session}
        try:
            p = event['params']
            result = await self.service.execute_tool(context=context, tool=p['tool'],
                                                     arguments=p['args'], call_id=event['id'])
            params.update(ok=True, result=result)
        except OPAError as exc:
            params.update(ok=False, error=exc.as_dict() if isinstance(exc, RPCError)
                          else {'reason': str(exc)})
        return {'jsonrpc': '2.0', 'method': 'opa.call.ack', 'params': params}
