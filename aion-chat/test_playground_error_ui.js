'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'static', 'playground.js'), 'utf8');

function extract(name, next) {
  const start = source.indexOf(`function ${name}(`);
  const end = source.indexOf(next, start);
  assert.ok(start >= 0 && end > start);
  return source.slice(start, end);
}

function harness(response, handleSSE) {
  const logs = [];
  let finished = 0;
  let readerOpened = false;
  const body = response.body;
  if (body && typeof body.getReader === 'function') {
    const getReader = body.getReader.bind(body);
    response.body = {
      getReader() {
        readerOpened = true;
        return getReader();
      },
    };
  }
  const context = {
    instructionInput: { value: '去倒杯水', disabled: false, focus() {} },
    sendBtn: { textContent: '', classList: { add() {}, remove() {} } },
    isRunning: false,
    isConnected: true,
    currentServer: 'demo',
    addLog(type, content) { logs.push([type, content]); },
    showLiveLog() {},
    finishRun() { finished += 1; },
    getCurrentConvId: () => '',
    fetch: async () => response,
    handleSSE: handleSSE || (() => {}),
    JSON,
    TextDecoder,
  };
  vm.createContext(context);
  vm.runInContext('async ' + extract('sendInstruction', 'function finishRun('), context);
  return {
    context,
    logs,
    get finished() { return finished; },
    get readerOpened() { return readerOpened; },
  };
}

test('JSON configuration error is shown in the log and ends the run', async () => {
  const h = harness({
    ok: true,
    headers: { get: () => 'application/json' },
    json: async () => ({ ok: false, error: '未配置可用的 OpenAI 兼容模型线路' }),
    body: {},
  });

  await h.context.sendInstruction();

  assert.deepEqual(
    h.logs.filter(([type]) => type === 'error'),
    [['error', '未配置可用的 OpenAI 兼容模型线路']],
  );
  assert.equal(h.finished, 1);
  assert.equal(h.readerOpened, false);
});

test('server not connected JSON error is shown in the log', async () => {
  const h = harness({
    ok: true,
    headers: { get: () => 'application/json; charset=utf-8' },
    json: async () => ({ ok: false, error: 'demo 未连接' }),
    body: {},
  });

  await h.context.sendInstruction();

  assert.deepEqual(
    h.logs.filter(([type]) => type === 'error'),
    [['error', 'demo 未连接']],
  );
  assert.equal(h.finished, 1);
});

test('SSE responses still stream events through the reader unchanged', async () => {
  const events = [];
  const payload = new TextEncoder().encode('event: text\ndata: "你好"\n\n');
  const h = harness({
    ok: true,
    headers: { get: () => 'text/event-stream' },
    body: {
      getReader: () => {
        let sent = false;
        return {
          read: async () => {
            if (sent) return { done: true, value: undefined };
            sent = true;
            return { done: false, value: payload };
          },
        };
      },
    },
  }, (event, data) => events.push([event, data]));

  await h.context.sendInstruction();

  assert.deepEqual(events, [['text', '你好']]);
  assert.equal(h.readerOpened, true);
  assert.equal(h.finished, 1);
});
