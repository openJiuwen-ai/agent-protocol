"""In-memory OPA mock. Run: python server.py."""
import copy
import json
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import yaml
from jsonschema import Draft202012Validator

SPEC = Path(__file__).with_name('openapi.yaml')
EXTENSION = 'https://opa.example/extensions/agent-directory/v1'


class ApiFailure(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def fail(status, code):
    raise ApiFailure(status, code)


def account(name):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9.-]+', name) or name in ('.', '..'):
        fail(400, 'INVALID_ARGUMENT')
    return name.lower()


def _log_directory_responses(app):
    """Log public ARD exchanges for the local smoke example."""
    async def trace(scope, receive, send):
        path = scope.get("path")
        if scope["type"] != "http" or path not in ("/ard/v1/agents", "/ard/v1/search"):
            await app(scope, receive, send)
            return
        status = None
        preview = bytearray()
        body_size = 0

        async def traced_send(message):
            nonlocal status, body_size
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                body = message.get("body", b"")
                body_size += len(body)
                preview.extend(body[:4096 - len(preview)])
                if not message.get("more_body", False):
                    text = preview.decode("utf-8", errors="replace")
                    suffix = " …" if body_size > len(preview) else ""
                    query = scope["query_string"].decode("ascii", errors="replace")
                    url = f"{path}?{query}" if query else path
                    print(f"OPA_DEBUG registry {scope['method']} {url} -> HTTP {status} {text}{suffix}", flush=True)
            await send(message)

        await app(scope, receive, traced_send)

    return trace


def create_app(domain='acme.com', heartbeat=False, clock=time.monotonic, *, seed_bob=False, test_public_keys=None):
    app = FastAPI(title='Mock OPA organization center')
    contract = yaml.safe_load(SPEC.read_text(encoding='utf-8'))
    def expand(value):
        if isinstance(value, list):
            return [expand(x) for x in value]
        if not isinstance(value, dict):
            return value
        result = {}
        if '$ref' in value:
            target = contract
            for segment in value['$ref'][2:].split('/'):
                target = target[segment]
            result.update(expand(target))
        for key, item in value.items():
            if key != '$ref':
                expanded = expand(item)
                if key == 'properties' and key in result:
                    result[key].update(expanded)
                else:
                    result[key] = expanded
        return result
    members, sessions, business, leases = {}, {}, {}, {}
    cursors = {}
    app.state.members = members

    def identifier(name):
        return f'urn:air:{domain}:agent/{name}/jiuwen'

    def add(name, password, card, admin=False):
        profile = {k: v for k, v in card.items() if k not in ('name', 'description', 'skills')}
        members[name] = dict(password=password, admin=admin, revision=1, version=0, binding=None,
                             view=dict(name=name, description=card.get('description', ''), skills=card.get('skills', []),
                                       semanticOptIn=False, a2aProfile=profile))

    add('admin', 'admin-password', {'name': 'admin'}, True)

    @app.exception_handler(ApiFailure)
    async def error(request, exc):
        return JSONResponse({'errorCode': exc.code, 'message': exc.code}, status_code=exc.status)

    @app.middleware('http')
    async def no_store(request, call_next):
        # Validate JSON against the supplied OpenAPI 3.1 schemas before dispatch.
        route = request.url.path
        if route.startswith('/opa/v1/leases/'):
            route = '/opa/v1/leases/{username}/{bindingVersion}'
        operation = contract.get('paths', {}).get(route, {}).get(request.method.lower(), {})
        schema = operation.get('requestBody', {}).get('content', {}).get('application/json', {}).get('schema')
        if schema:
            try:
                payload = await request.json()
                Draft202012Validator(expand(schema)).validate(payload)
                skills = payload.get('skills', payload.get('agentCard', {}).get('skills', []))
                if len({skill['id'] for skill in skills}) != len(skills):
                    raise ValueError('duplicate skill ID')
            except Exception:
                return JSONResponse({'errorCode': 'INVALID_ARGUMENT', 'message': 'Invalid request body'}, status_code=400,
                                    headers={'Cache-Control': 'no-store'})
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        return response

    async def body(request, required, allowed):
        try:
            value = await request.json()
        except (ValueError, UnicodeDecodeError):
            fail(400, 'INVALID_ARGUMENT')
        if not isinstance(value, dict) or not required <= value.keys() or value.keys() - allowed:
            fail(400, 'INVALID_ARGUMENT')
        return value

    def auth(request, tokens):
        token = request.headers.get('authorization', '').removeprefix('Bearer ')
        if token not in tokens:
            fail(401, 'UNAUTHENTICATED')
        return tokens[token]

    def management(request, write=False):
        name = sessions.get(request.cookies.get('opa_session'))
        if name is None:
            fail(401, 'UNAUTHENTICATED')
        if write and request.headers.get('origin') and request.headers['origin'].rstrip('/') != str(request.base_url).rstrip('/'):
            fail(403, 'PERMISSION_DENIED')
        return name

    def view(name):
        return dict(copy.deepcopy(members[name]['view']), revision=f'{identifier(name)}#{members[name]["revision"]}')

    def static(card):
        forbidden = {'signatures', 'agentState', 'bindingVersion', 'messagePublicKey', 'accessToken',
                     'leaseToken', 'password', 'initialPassword', 'opa_session'}
        if forbidden & card.keys() or card.get('supportedInterfaces'):
            fail(400, 'INVALID_ARGUMENT')
        if any(e.get('uri') == EXTENSION for e in card.get('capabilities', {}).get('extensions', [])):
            fail(400, 'INVALID_ARGUMENT')
        if 'gatewayMtls' in card.get('securitySchemes', {}) or any('gatewayMtls' in x.get('schemes', {}) for x in card.get('securityRequirements', [])):
            fail(400, 'INVALID_ARGUMENT')

    @app.post('/opa/v1/sessions')
    async def login(request: Request):
        data = await body(request, {'username', 'password'}, {'username', 'password', 'purpose'})
        name = account(data['username'])
        purpose = data.get('purpose', 'binding')
        if purpose not in ('binding', 'management'):
            fail(400, 'INVALID_ARGUMENT')
        if name not in members or members[name]['password'] != data['password']:
            fail(401, 'UNAUTHENTICATED')
        token = secrets.token_urlsafe(32)
        if purpose == 'management':
            sessions[token] = name
            response = Response(status_code=204)
            response.set_cookie('opa_session', token, secure=True, httponly=True, samesite='lax')
            return response
        business[token] = name
        return {'accessToken': token}

    @app.post('/opa/v1/members', status_code=201)
    async def member(request: Request):
        if not members[management(request, True)]['admin']:
            fail(403, 'PERMISSION_DENIED')
        data = await body(request, {'agentCard', 'initialPassword'}, {'agentCard', 'initialPassword'})
        card = data['agentCard']
        if not isinstance(card, dict) or not isinstance(data['initialPassword'], str) or not data['initialPassword']:
            fail(400, 'INVALID_ARGUMENT')
        name = account(card.get('name'))
        static(card)
        if name in members:
            fail(409, 'MEMBER_ALREADY_EXISTS')
        add(name, data['initialPassword'], card)
        return {'username': name}

    @app.get('/opa/v1/me/card')
    async def get_card(request: Request):
        return view(management(request))

    @app.patch('/opa/v1/me/card')
    async def patch(request: Request):
        name = management(request, True)
        data = await body(request, {'revision'}, {'revision', 'description', 'skills', 'semanticOptIn', 'a2aProfile', 'availability', 'unreachableHint'})
        if len(data) < 2:
            fail(400, 'INVALID_ARGUMENT')
        if data.pop('revision') != view(name)['revision']:
            fail(409, 'REVISION_CONFLICT')
        merged = dict(members[name]['view'], **data)
        if merged['semanticOptIn'] and not (merged['description'] or merged['skills']):
            fail(400, 'INVALID_ARGUMENT')
        static(merged['a2aProfile'])
        for k in ('availability', 'unreachableHint'):
            if merged.get(k, 1) is None:
                merged.pop(k)
        if merged != members[name]['view']:
            members[name]['view'] = merged
            members[name]['revision'] += 1
        return view(name)

    def active(binding):
        return binding and not binding['closed'] and (not heartbeat or clock() < binding['expires'])

    @app.post('/opa/v1/me/bindings')
    async def publish(request: Request):
        name = auth(request, business)
        data = await body(request, {'supportedInterfaces', 'messagePublicKey'}, {'supportedInterfaces', 'messagePublicKey'})
        key = request.headers.get('idempotency-key')
        if not key or not isinstance(data['supportedInterfaces'], list) or not data['supportedInterfaces']:
            fail(400, 'INVALID_ARGUMENT')
        if not isinstance(data['messagePublicKey'], str) or not re.fullmatch(r'MCowBQYDK2VwAyEA[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]', data['messagePublicKey']):
            fail(400, 'INVALID_ARGUMENT')
        for interface in data['supportedInterfaces']:
            if not isinstance(interface, dict):
                fail(400, 'INVALID_ARGUMENT')
            url = urlsplit(interface.get('url', ''))
            if url.scheme.lower() != 'https' or not url.hostname or url.hostname in ('localhost', '0.0.0.0', '::', '::1') or url.hostname.startswith('127.') or not interface.get('protocolBinding') or not interface.get('protocolVersion'):
                fail(400, 'INVALID_ARGUMENT')
        m = members[name]
        session = request.headers['authorization']
        history = m.setdefault('operations', {})
        op = (session, key)
        if op in history:
            old = history[op]
            if old['data'] != data:
                fail(409, 'IDEMPOTENCY_CONFLICT')
            if old is not m['binding']:
                fail(409, 'BINDING_REPLACED')
            if not active(old):
                fail(409, 'BINDING_INACTIVE')
            return old['result']
        if any(n != name and x['binding'] and x['binding']['data']['messagePublicKey'] == data['messagePublicKey'] for n, x in members.items()):
            fail(409, 'KEY_ALREADY_BOUND')
        m['version'] += 1
        token = secrets.token_urlsafe(32)
        result = dict(bindingVersion=m['version'], heartbeatEnabled=heartbeat, leaseToken=token)
        binding = dict(data=data, result=result, closed=False, expires=clock() + 90, seq=1)
        m['binding'] = history[op] = binding
        leases[token] = (name, m['version'], binding)
        return JSONResponse(result, status_code=201)

    async def lease(request, username, version, closing=False):
        name, saved_version, binding = auth(request, leases)
        if name != username or saved_version != version:
            fail(401, 'UNAUTHENTICATED')
        if members[name]['binding'] is not binding:
            fail(409, 'BINDING_REPLACED')
        if closing:
            binding['closed'] = True
            return Response(status_code=204)
        if not active(binding):
            fail(409, 'BINDING_INACTIVE')
        if not heartbeat:
            fail(409, 'HEARTBEAT_DISABLED')
        data = await body(request, {'seq'}, {'seq'})
        seq = data['seq']
        if type(seq) is not int or seq < 2:
            fail(400, 'INVALID_ARGUMENT')
        if seq < binding['seq']:
            fail(409, 'STALE_SEQUENCE')
        if seq > binding['seq']:
            binding.update(seq=seq, expires=clock() + 90)
        return Response(status_code=204)

    @app.put('/opa/v1/leases/{username}/{version}')
    async def renew(request: Request, username: str, version: int):
        return await lease(request, username, version)

    @app.delete('/opa/v1/leases/{username}/{version}')
    async def close(request: Request, username: str, version: int):
        return await lease(request, username, version, True)

    @app.get('/ard/v1/agents')
    async def find(request: Request):
        match = re.fullmatch(r"[ \t]*displayName[ \t]*=[ \t]*'([A-Za-z0-9.-]+)'[ \t]*", request.query_params.get('filter', ''))
        if not match:
            fail(400, 'INVALID_ARGUMENT')
        name = account(match[1])
        if name not in members:
            return {'items': []}
        m = members[name]
        binding = m['binding']
        online = active(binding)
        data = copy.deepcopy(m['view']['a2aProfile'])
        data.update(name=name, description=m['view']['description'], skills=m['view']['skills'],
                    supportedInterfaces=binding['data']['supportedInterfaces'] if online else [])
        params = {'agentState': 'online' if online else ('offline' if binding else 'pending')}
        if online:
            params['messagePublicKey'] = binding['data']['messagePublicKey']
        else:
            if 'availability' in m['view']:
                params['availability'] = {'state': m['view']['availability']}
            if 'unreachableHint' in m['view']:
                params['unreachableHint'] = m['view']['unreachableHint']
        data.setdefault('capabilities', {}).setdefault('extensions', []).append(dict(uri=EXTENSION, required=True, params=params))
        return {'items': [dict(identifier=identifier(name), type='application/agent-card+json', data=data)]}

    @app.post('/ard/v1/search')
    async def search(request: Request):
        data = await request.json()
        query = data['query']
        terms = query['text'].lower().split()
        capabilities = query.get('filter', {}).get('capabilities', [])
        if isinstance(capabilities, str):
            capabilities = [capabilities]
        candidates = []
        for name, member in sorted(members.items()):
            card = member['view']
            if not card['semanticOptIn']:
                continue
            if capabilities and not any(s['id'] in capabilities for s in card['skills']):
                continue
            text = json.dumps({'description': card['description'], 'skills': card['skills']}, ensure_ascii=False).lower()
            hits = sum(term in text for term in terms)
            if hits:
                candidates.append(dict(identifier=identifier(name), displayName=name,
                                       score=round(100 * hits / len(terms)),
                                       source=str(request.base_url).rstrip('/') + '/ard/v1'))
        candidates.sort(key=lambda x: (-x['score'], x['displayName']))
        fingerprint = json.dumps(query, sort_keys=True)
        offset = 0
        if data.get('pageToken') in cursors:
            saved, position = cursors[data['pageToken']]
            if saved == fingerprint:
                offset = position
        size = data.get('pageSize', 10)
        result = {'results': candidates[offset:offset + size]}
        if offset + size < len(candidates):
            token = secrets.token_urlsafe(24)
            cursors[token] = (fingerprint, offset + size)
            result['pageToken'] = token
        if data.get('federation') == 'referrals':
            result['referrals'] = []
        return result

    public_keys = {"bob": "MCowBQYDK2VwAyEA" + "A" * 43} if seed_bob else {}
    public_keys.update(test_public_keys or {})
    for name, public_key in public_keys.items():
        add(name, f"demo-{name}-password", {"name": name})
        members[name]["version"] = 1
        members[name]["binding"] = {
            "data": {"supportedInterfaces": [{"url": f"https://{name}.example/a2a",
                      "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
                     "messagePublicKey": public_key},
            "closed": False, "expires": clock() + 90,
        }

    # Serve the authoritative contract instead of an inferred mock schema.
    app.openapi = lambda: yaml.safe_load(SPEC.read_text(encoding='utf-8'))
    return app


app = create_app()

if __name__ == '__main__':
    import argparse
    import uvicorn
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=9081)
    parser.add_argument('--domain', default='acme.com')
    parser.add_argument('--heartbeat', action='store_true')
    parser.add_argument('--seed-bob', action='store_true')
    parser.add_argument('--test-public-keys', type=Path)
    parser.add_argument('--debug-directory', action='store_true', help='Log public ARD responses')
    parser.add_argument('--ssl-certfile')
    parser.add_argument('--ssl-keyfile')
    args = parser.parse_args()
    keys = json.loads(args.test_public_keys.read_text(encoding="utf-8")) if args.test_public_keys else None
    app = create_app(args.domain, args.heartbeat, seed_bob=args.seed_bob, test_public_keys=keys)
    if args.debug_directory:
        app = _log_directory_responses(app)
    uvicorn.run(app, host='127.0.0.1', port=args.port, ssl_certfile=args.ssl_certfile, ssl_keyfile=args.ssl_keyfile)
