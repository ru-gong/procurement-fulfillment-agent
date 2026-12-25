// Zero-dependency WebSocket unread-event listener (Node.js 22+ native WebSocket).
// Holds NO shell, LLM, ledger, or supplier-sending capabilities.
import fs from 'node:fs';
import { EventStore } from './state.mjs';

export { EventStore };

export function loadApiKey(env = process.env) {
  if (env.PFA_IM_API_KEY_FILE) {
    const filename = env.PFA_IM_API_KEY_FILE;
    const info = fs.lstatSync(filename);
    if (!info.isFile() || info.isSymbolicLink() || (info.mode & 0o777) !== 0o600 || (process.getuid && info.uid !== process.getuid())) {
      throw new Error('api_key_file_requires_owned_regular_0600');
    }
    const fd = fs.openSync(filename, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
    let key;
    try {
      const verified = fs.fstatSync(fd);
      if (verified.ino !== info.ino || verified.dev !== info.dev || (verified.mode & 0o777) !== 0o600) {
        throw new Error('api_key_file_changed');
      }
      key = fs.readFileSync(fd, 'utf8').trim();
    } finally {
      fs.closeSync(fd);
    }
    if (!key || key.includes('\n') || key.length > 4096) throw new Error('invalid_api_key');
    return key;
  }
  const key = env.PFA_IM_API_KEY?.trim();
  if (!key || key.includes('\n') || key.length > 4096) throw new Error('api_key_required');
  return key;
}

const realClock = { now: () => Date.now(), setTimeout, clearTimeout, setInterval, clearInterval };

export class UnreadEventReceiver {
  constructor({
    store,
    runtimeDir,
    targetGroup = process.env.PFA_TARGET_GROUP,
    wsUrl = process.env.PFA_IM_WS_URL ?? 'ws://127.0.0.1:8765/ws',
    onPending = () => {},
    keyProvider = () => loadApiKey(),
    webSocketFactory = url => new WebSocket(url),
    clock = realClock,
    random = Math.random,
    heartbeatMs = 15000,
    pongTimeoutMs = 45000,
    reconnectMinMs = 1000,
    reconnectMaxMs = 60000,
  } = {}) {
    this.targetGroup = store ? store.targetGroup : targetGroup;
    this.store = store ?? new EventStore(runtimeDir, { targetGroup: this.targetGroup, now: () => clock.now() });
    this.wsUrl = wsUrl;
    this.onPending = onPending;
    this.keyProvider = keyProvider;
    this.webSocketFactory = webSocketFactory;
    this.clock = clock;
    this.random = random;
    this.heartbeatMs = heartbeatMs;
    this.pongTimeoutMs = pongTimeoutMs;
    this.reconnectMinMs = reconnectMinMs;
    this.reconnectMaxMs = reconnectMaxMs;
    this.stopped = true;
    this.connectionNumber = 0;
    this.subscriptions = 0;
    this.attempt = 0;
    this.socket = null;
    this.heartbeat = null;
    this.reconnectTimer = null;
    this.pendingPings = new Set();
  }

  time() {
    return new Date(this.clock.now()).toISOString();
  }

  start() {
    if (!this.stopped) throw new Error('receiver_already_started');
    this.keyProvider();
    this.stopped = false;
    this.connect();
  }

  notify(event) {
    if (!event) return;
    try {
      Promise.resolve(this.onPending(event)).catch(() => {
        this.store.updateHealth({ consumer_callback_error: 'callback_failed_pending_retained' });
      });
    } catch {
      this.store.updateHealth({ consumer_callback_error: 'callback_failed_pending_retained' });
    }
  }

  connect() {
    if (this.stopped) return;
    const connectionNumber = ++this.connectionNumber;
    this.authenticated = false;
    this.subscribed = false;
    this.pendingPings.clear();
    this.lastPongAt = this.clock.now();
    this.store.updateHealth({ connection: 'connecting' });
    let key;
    try {
      key = this.keyProvider();
      this.socket = this.webSocketFactory(this.wsUrl);
    } catch {
      this.disconnect('connection_setup_failed');
      return;
    }
    const socket = this.socket;
    const isCurrent = () => !this.stopped && this.socket === socket && this.connectionNumber === connectionNumber;

    socket.addEventListener('open', () => {
      if (!isCurrent()) return;
      this.store.updateHealth({ connection: 'authenticating', last_connected_at: this.time() });
      this.send({ op: 'auth', api_key: key });
      key = '';
    });

    socket.addEventListener('message', event => {
      if (!isCurrent()) return;
      const raw = String(event.data);
      if (raw.length > 65536) {
        this.disconnect('oversize_event');
        return;
      }
      let message;
      try {
        message = JSON.parse(raw);
      } catch {
        this.disconnect('invalid_json_event');
        return;
      }
      if (message.type === 'authed') {
        if (message.ok !== true) {
          this.disconnect('authentication_failed');
          return;
        }
        if (this.authenticated) return;
        this.authenticated = true;
        this.send({ op: 'subscribe', conversations: [this.targetGroup], snapshot: false, replace: true });
        this.ping();
      } else if (message.type === 'subscribed') {
        if (!this.authenticated || !Array.isArray(message.conversations) || message.conversations.length !== 1 || message.conversations[0] !== this.targetGroup) {
          this.disconnect('subscription_mismatch');
          return;
        }
        if (this.subscribed) return;
        this.subscribed = true;
        this.store.updateHealth({ connection: 'subscribed', last_subscribed_at: this.time() });
        const reason = this.subscriptions++ === 0 ? 'first_connection_reconcile' : 'reconnected_reconcile';
        this.notify(this.store.markPending(reason));
      } else if (message.type === 'pong') {
        if (!this.pendingPings.has(message.t)) return;
        this.pendingPings.delete(message.t);
        this.lastPongAt = this.clock.now();
        this.store.updateHealth({ last_pong_at: this.time() });
        if (this.subscribed) this.attempt = 0;
      } else if (message.type === 'unread' && this.subscribed) {
        this.notify(this.store.observeUnread(message));
      } else if (message.type === 'notice') {
        this.store.updateHealth({ notice_received_at: this.time() });
      } else if (message.type === 'error') {
        this.disconnect('server_error');
      }
    });

    socket.addEventListener('error', () => {
      if (isCurrent()) this.disconnect('transport_error');
    });
    socket.addEventListener('close', () => {
      if (isCurrent()) this.disconnect('transport_closed');
    });

    this.heartbeat = this.clock.setInterval(() => {
      if (!isCurrent()) return;
      if (this.clock.now() - this.lastPongAt >= this.pongTimeoutMs) {
        this.disconnect('pong_timeout');
        return;
      }
      if (this.authenticated) this.ping();
    }, this.heartbeatMs);
  }

  ping() {
    if (this.socket?.readyState !== 1) return;
    const token = this.clock.now();
    this.pendingPings.add(token);
    while (this.pendingPings.size > 4) {
      this.pendingPings.delete(this.pendingPings.values().next().value);
    }
    this.send({ op: 'ping', t: token });
  }

  send(payload) {
    try {
      if (this.socket?.readyState !== 1) return false;
      this.socket.send(JSON.stringify(payload));
      return true;
    } catch {
      this.disconnect('transport_send_failed');
      return false;
    }
  }

  disconnect(reason) {
    if (this.stopped) return;
    const wasSubscribed = this.subscribed;
    const socket = this.socket;
    this.socket = null;
    this.subscribed = false;
    this.authenticated = false;
    if (this.heartbeat !== null) this.clock.clearInterval(this.heartbeat);
    this.heartbeat = null;
    this.store.updateHealth({ connection: 'disconnected', last_disconnect_at: this.time(), disconnect_reason: reason });
    if (wasSubscribed) this.store.markPending('connection_lost');
    if (socket && socket.readyState < 2) {
      try { socket.close(1000, 'reconnect'); } catch {}
    }
    if (this.reconnectTimer !== null) this.clock.clearTimeout(this.reconnectTimer);
    const nominal = Math.min(this.reconnectMaxMs, this.reconnectMinMs * 2 ** Math.min(this.attempt++, 10));
    const delay = Math.min(this.reconnectMaxMs, Math.max(1, Math.floor(nominal * (0.75 + this.random() * 0.5))));
    this.reconnectTimer = this.clock.setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }

  requestReconcile(reason = 'manual_reconcile', requestId = null) {
    const event = requestId === null
      ? this.store.markPending(reason)
      : this.store.markPendingOnce(reason, requestId);
    this.notify(event);
    return event;
  }

  stop() {
    if (this.stopped) return;
    this.stopped = true;
    if (this.reconnectTimer !== null) this.clock.clearTimeout(this.reconnectTimer);
    if (this.heartbeat !== null) this.clock.clearInterval(this.heartbeat);
    this.reconnectTimer = null;
    this.heartbeat = null;
    const socket = this.socket;
    this.socket = null;
    if (socket?.readyState === 1) {
      if (this.subscribed) {
        try { socket.send(JSON.stringify({ op: 'unsubscribe', conversations: [this.targetGroup] })); } catch {}
      }
      try { socket.close(1000, 'receiver stopped'); } catch {}
    } else if (socket?.readyState === 0) {
      try { socket.close(); } catch {}
    }
    this.store.updateHealth({ connection: 'stopped' });
  }
}
