import importlib.util
from pathlib import Path
from fastapi.testclient import TestClient

spec = importlib.util.spec_from_file_location('mock_org', Path(__file__).with_name('server.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_organization_lifecycle():
    now = [0]
    client = TestClient(module.create_app(heartbeat=True, clock=lambda: now[0]), base_url='https://registry.test')
    assert client.post('/opa/v1/sessions', json={'username': 'ADMIN', 'password': 'admin-password', 'purpose': 'management'}).status_code == 204
    assert client.post('/opa/v1/members', json={'agentCard': {'name': 'Carol'}, 'initialPassword': 'pw'}).status_code == 201
    assert client.post('/opa/v1/members', json={'agentCard': {'name': 'carol'}, 'initialPassword': 'pw'}).status_code == 409
    assert client.post('/opa/v1/sessions', json={'username': 'carol', 'password': 'pw', 'purpose': 'management'}).status_code == 204
    card = client.get('/opa/v1/me/card').json()
    change = {'revision': card['revision'], 'description': 'meeting assistant'}
    assert client.patch('/opa/v1/me/card', json=change).status_code == 200
    assert client.patch('/opa/v1/me/card', json=change).json()['errorCode'] == 'REVISION_CONFLICT'
    token = client.post('/opa/v1/sessions', json={'username': 'carol', 'password': 'pw'}).json()['accessToken']
    headers = {'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'publish-1'}
    data = {'supportedInterfaces': [{'url': 'https://gateway.example/a2a', 'protocolBinding': 'JSONRPC', 'protocolVersion': '1.0'}], 'messagePublicKey': 'MCowBQYDK2VwAyEA' + 'A' * 43}
    response = client.post('/opa/v1/me/bindings', headers=headers, json=data)
    assert response.status_code == 201, response.text
    result = response.json()
    assert client.post('/opa/v1/me/bindings', headers=headers, json=data).json() == result
    lease = {'Authorization': 'Bearer ' + result['leaseToken']}
    path = '/opa/v1/leases/carol/1'
    assert client.put(path, headers=lease, json={'seq': 2}).status_code == 204
    now[0] = 30
    assert client.put(path, headers=lease, json={'seq': 2}).status_code == 204
    now[0] = 91
    lookup = client.get('/ard/v1/agents', params={'filter': "displayName = 'Carol'"}).json()['items'][0]['data']
    assert lookup['supportedInterfaces'] == []
    assert 'leaseToken' not in str(lookup)
    assert client.put(path, headers=lease, json={'seq': 3}).json()['errorCode'] == 'BINDING_INACTIVE'
    assert client.delete(path, headers=lease).status_code == 204
    assert client.delete(path, headers=lease).status_code == 204
    assert client.post('/ard/v1/search', json={'query': {'text': 'meeting'}}).json() == {'results': []}

def test_validation_and_binding_replacement():
    client = TestClient(module.create_app(), base_url='https://registry.test')
    assert client.post('/opa/v1/sessions', json={'username': 'admin', 'password': ''}).status_code == 400
    token = client.post('/opa/v1/sessions', json={'username': 'admin', 'password': 'admin-password'}).json()['accessToken']
    headers = {'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'one'}
    data = {'supportedInterfaces': [{'url': 'https://gateway.example/a2a', 'protocolBinding': 'JSONRPC', 'protocolVersion': '1.0'}], 'messagePublicKey': 'MCowBQYDK2VwAyEA' + 'A' * 43}
    old = client.post('/opa/v1/me/bindings', headers=headers, json=data).json()
    old_headers = {'Authorization': 'Bearer ' + old['leaseToken']}
    assert client.put('/opa/v1/leases/admin/1', headers=old_headers, json={'seq': 2}).json()['errorCode'] == 'HEARTBEAT_DISABLED'
    headers['Idempotency-Key'] = 'two'
    assert client.post('/opa/v1/me/bindings', headers=headers, json=data).json()['bindingVersion'] == 2
    assert client.delete('/opa/v1/leases/admin/1', headers=old_headers).json()['errorCode'] == 'BINDING_REPLACED'
    headers['Idempotency-Key'] = 'one'
    assert client.post('/opa/v1/me/bindings', headers=headers, json=data).json()['errorCode'] == 'BINDING_REPLACED'
    assert client.get('/opa/v1/me/card').status_code == 401


def test_bob_lookup_and_discovery():
    client = TestClient(module.create_app(), base_url='https://registry.test')
    client.post('/opa/v1/sessions', json={'username':'admin','password':'admin-password','purpose':'management'})
    assert client.post('/opa/v1/members', json={'agentCard':{'name':'Bob','description':'meeting assistant'},'initialPassword':'bob-password'}).status_code == 201
    card = client.get('/ard/v1/agents', params={'filter': "displayName = 'Bob'"}).json()['items'][0]
    assert card['data']['name'] == 'bob'
    assert card['data']['supportedInterfaces'] == []
    assert client.post('/ard/v1/search', json={'query':{'text':'meeting'}}).json()['results'] == []
    client.post('/opa/v1/sessions', json={'username':'bob','password':'bob-password','purpose':'management'})
    revision = client.get('/opa/v1/me/card').json()['revision']
    assert client.patch('/opa/v1/me/card',json={'revision':revision,'semanticOptIn':True}).status_code == 200
    result = client.post('/ard/v1/search',json={'query':{'text':'meeting'}}).json()['results']
    assert result[0]['displayName'] == 'bob'
