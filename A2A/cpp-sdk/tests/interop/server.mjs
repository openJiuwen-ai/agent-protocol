import express from 'express';
import { TaskState } from '@a2a-js/sdk';
import { AgentEvent, DefaultRequestHandler, InMemoryTaskStore } from '@a2a-js/sdk/server';
import { jsonRpcHandler, UserBuilder } from '@a2a-js/sdk/server/express';

const card = {
    name: 'Interop', description: 'Wait for input', version: '1.0.0',
    capabilities: {streaming: true},
    skills: [{id: 'wait', name: 'Wait', description: 'Wait for input', tags: ['test']}],
    defaultInputModes: ['text/plain'], defaultOutputModes: ['text/plain'],
    supportedInterfaces: [{protocolBinding: 'JSONRPC', protocolVersion: '1.0',
        url: 'http://127.0.0.1:18765/jsonrpc'}],
};
const executor = {
    async execute({taskId, contextId, userMessage}, bus) {
        bus.publish(AgentEvent.task({id: taskId, contextId, history: [userMessage], artifacts: [],
            status: {state: TaskState.TASK_STATE_WORKING}}));
        bus.publish(AgentEvent.artifactUpdate({taskId, contextId, lastChunk: true,
            artifact: {artifactId: 'echo', parts: [{content: {$case: 'text', value: 'hello'}}]}}));
        bus.publish(AgentEvent.statusUpdate({taskId, contextId,
            status: {state: TaskState.TASK_STATE_INPUT_REQUIRED, timestamp: new Date().toISOString()}}));
        bus.finished();
    },
    async cancelTask(taskId, bus) {
        bus.publish(AgentEvent.statusUpdate({taskId, status: {state: TaskState.TASK_STATE_CANCELED}}));
        bus.finished();
    },
};
const app = express();
app.get('/.well-known/agent-card.json', (_, response) => response.json(card));
const requestHandler = new DefaultRequestHandler(card, new InMemoryTaskStore(), executor);
app.use('/jsonrpc', express.json(), jsonRpcHandler({requestHandler, userBuilder: UserBuilder.noAuthentication}));
app.listen(18765, '127.0.0.1');
