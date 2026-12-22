import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { Role, TaskState } from '@a2a-js/sdk';
import { JsonRpcTransportFactory } from '@a2a-js/sdk/client';

const card = await (await fetch('http://127.0.0.1:18765/.well-known/agent-card.json')).json();
const endpoint = card.supportedInterfaces.find(i => i.protocolBinding === 'JSONRPC' && i.protocolVersion === '1.0');
const client = await new JsonRpcTransportFactory().create(endpoint.url, card);
function request() {
    return {tenant: '', message: {messageId: randomUUID(), role: Role.ROLE_USER,
        parts: [{content: {$case: 'text', value: 'hello'}}], referenceTaskIds: [], extensions: []}};
}
const result = await client.sendMessage(request());
assert.ok(result.id);
const params = {tenant: '', id: result.id};
assert.equal((await client.getTask(params)).id, params.id);
const page = await client.listTasks({tenant: '', contextId: result.contextId, status: 0, pageToken: '', pageSize: 1});
assert.equal(page.tasks[0].id, params.id);
assert.equal(page.tasks[0].artifacts.length, 0);
const snapshots = await Array.fromAsync(client.resubscribeTask(params));
assert.equal(snapshots[0].payload.value.id, params.id);
assert.equal((await client.cancelTask(params)).status.state, TaskState.TASK_STATE_CANCELED);
assert.equal((await client.getTask(params)).status.state, TaskState.TASK_STATE_CANCELED);
await assert.rejects(client.getTask({...params, id: randomUUID()}), /not found/i);
const events = await Array.fromAsync(client.sendMessageStream(request()));
assert.ok(events.some(event => event.payload?.$case === 'statusUpdate' &&
    event.payload.value.status.state === TaskState.TASK_STATE_INPUT_REQUIRED));
const filters = {tenant: '', contextId: '', status: 0, pageToken: '', pageSize: 1, includeArtifacts: true};
const first = await client.listTasks(filters);
assert.equal(first.totalSize, 2);
assert.ok(first.nextPageToken);
assert.equal(first.tasks[0].artifacts[0].parts[0].content.value, 'hello');
const last = await client.listTasks({...filters, pageToken: first.nextPageToken});
assert.equal(last.tasks[0].id, params.id);
assert.equal(last.nextPageToken, '');
await assert.rejects(client.listTasks({...filters, pageSize: 101}), /pageSize/i);
