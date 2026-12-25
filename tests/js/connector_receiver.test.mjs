import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { EventStore } from '../../src/pfa/connector/js/state.mjs';
import { UnreadEventReceiver } from '../../src/pfa/connector/js/receiver.mjs';

class FakeSocket {
  constructor() {
    this.readyState = 0;
    this.sent = [];
    this.listeners = new Map();
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  emit(type, payload) {
    for (const fn of this.listeners.get(type) ?? []) fn(payload);
  }
  send(raw) {
    this.sent.push(JSON.parse(raw));
  }
  close() {
    this.readyState = 3;
  }
}

test('EventStore tracks generations, badge/dot changes, idempotent requests, and ack', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pfa-state-'));
  fs.chmodSync(dir, 0o700);
  try {
    const store = new EventStore(dir, { targetGroup: 'Acme & Vendor-Alpha', now: () => 1700000000000 });
    assert.equal(store.status().pending, false);

    // Unrelated group is ignored
    assert.equal(
      store.observeUnread({ type: 'unread', conversation: 'Other Group', visible: true, unread_count: 1, at: false }),
      null,
    );

    // First unread badge triggers first_connection_reconcile
    const e1 = store.observeUnread({ type: 'unread', conversation: 'Acme & Vendor-Alpha', visible: true, unread_count: 0, at: false });
    assert.equal(e1.generation, 1);
    assert.equal(e1.reason, 'first_connection_reconcile');

    // Dot-only notification triggers unread_changed
    const e2 = store.observeUnread({ type: 'unread', conversation: 'Acme & Vendor-Alpha', visible: true, unread_count: null, has_dot: true, at: false });
    assert.equal(e2.generation, 2);
    assert.equal(e2.reason, 'unread_changed');

    // Idempotent markPendingOnce records once per 64-hex request ID
    const reqId = 'a'.repeat(64);
    const once1 = store.markPendingOnce('manual_reconcile', reqId);
    const once2 = store.markPendingOnce('manual_reconcile', reqId);
    assert.equal(once1.already_recorded, false);
    assert.equal(once2.already_recorded, true);
    assert.equal(once1.generation, once2.generation);

    // Acknowledge generation 2 leaves generation 3 pending
    store.acknowledge(2);
    assert.equal(store.status().pending, true);
    assert.equal(store.status().acknowledged_generation, 2);
    store.acknowledge(3);
    assert.equal(store.status().pending, false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('UnreadEventReceiver authenticates, subscribes with snapshot:false, and handles unread + stop', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pfa-recv-'));
  fs.chmodSync(dir, 0o700);
  const sockets = [];
  const pendingEvents = [];
  let now = 1700000000000;
  const fakeClock = {
    now: () => now,
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 2,
    clearInterval: () => {},
  };
  try {
    const store = new EventStore(dir, { targetGroup: 'Acme & Vendor-Alpha', now: () => now });
    const receiver = new UnreadEventReceiver({
      store,
      wsUrl: 'ws://127.0.0.1:8765/ws',
      keyProvider: () => 'demo-key',
      webSocketFactory: () => {
        const s = new FakeSocket();
        sockets.push(s);
        return s;
      },
      onPending: ev => pendingEvents.push(ev),
      clock: fakeClock,
    });
    receiver.start();
    const sock = sockets[0];
    sock.readyState = 1;
    sock.emit('open');
    assert.deepEqual(sock.sent[0], { op: 'auth', api_key: 'demo-key' });

    sock.emit('message', { data: JSON.stringify({ type: 'authed', ok: true }) });
    assert.deepEqual(sock.sent[1], {
      op: 'subscribe',
      conversations: ['Acme & Vendor-Alpha'],
      snapshot: false,
      replace: true,
    });

    sock.emit('message', { data: JSON.stringify({ type: 'subscribed', conversations: ['Acme & Vendor-Alpha'] }) });
    assert.equal(store.status().health.connection, 'subscribed');
    assert.equal(pendingEvents.length, 1);

    // Unsubscribe cleanly on stop
    receiver.stop();
    assert.equal(store.status().health.connection, 'stopped');
    assert.equal(sock.sent.at(-1).op, 'unsubscribe');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
