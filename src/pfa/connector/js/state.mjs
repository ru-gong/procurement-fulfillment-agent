// Durable, zero-dependency event generation store with dead-PID lock reclaim.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';

const REASONS = new Set([
  'first_connection_reconcile',
  'reconnected_reconcile',
  'connection_lost',
  'visibility_gap',
  'unread_changed',
  'manual_reconcile',
  'scheduled_reconcile',
]);

function atomicJson(filename, value) {
  const temporary = `${filename}.${process.pid}.${crypto.randomUUID()}.tmp`;
  const fd = fs.openSync(temporary, 'wx', 0o600);
  try {
    fs.writeFileSync(fd, JSON.stringify(value, null, 2) + '\n');
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
  try {
    fs.renameSync(temporary, filename);
    const dirfd = fs.openSync(path.dirname(filename), 'r');
    try {
      fs.fsyncSync(dirfd);
    } finally {
      fs.closeSync(dirfd);
    }
  } finally {
    if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
  }
}

function readJson(filename, fallback) {
  try {
    return JSON.parse(fs.readFileSync(filename, 'utf8'));
  } catch (error) {
    if (error.code === 'ENOENT') return structuredClone(fallback);
    throw error;
  }
}

function withLock(filename, fn) {
  let fd;
  try {
    fd = fs.openSync(filename, 'wx', 0o600);
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
    let owner;
    try {
      owner = JSON.parse(fs.readFileSync(filename, 'utf8'));
    } catch {
      throw new Error('state_lock_busy');
    }
    if (!Number.isSafeInteger(owner.pid) || owner.pid <= 0) throw new Error('state_lock_busy');
    try {
      process.kill(owner.pid, 0);
      throw new Error('state_lock_busy');
    } catch (probe) {
      if (probe.code !== 'ESRCH') throw new Error('state_lock_busy');
    }
    fs.unlinkSync(filename);
    fd = fs.openSync(filename, 'wx', 0o600);
  }
  try {
    fs.writeFileSync(fd, JSON.stringify({ pid: process.pid }));
    fs.fsyncSync(fd);
    return fn();
  } finally {
    fs.closeSync(fd);
    fs.unlinkSync(filename);
  }
}

export class EventStore {
  constructor(runtimeDir, { targetGroup, now = () => Date.now() } = {}) {
    if (!runtimeDir || !path.isAbsolute(runtimeDir)) throw new Error('absolute_runtime_dir_required');
    if (!targetGroup || typeof targetGroup !== 'string') throw new Error('target_group_required');
    this.runtimeDir = runtimeDir;
    this.targetGroup = targetGroup;
    this.now = now;
    fs.mkdirSync(runtimeDir, { recursive: true, mode: 0o700 });
    const info = fs.lstatSync(runtimeDir);
    if (!info.isDirectory() || info.isSymbolicLink()) throw new Error('unsafe_runtime_dir');
    if ((info.mode & 0o077) !== 0) {
      fs.chmodSync(runtimeDir, 0o700);
    }
    this.eventsPath = path.join(runtimeDir, 'events.json');
    this.ackPath = path.join(runtimeDir, 'ack.json');
  }

  timestamp() {
    return new Date(this.now()).toISOString();
  }

  defaults() {
    return {
      version: 1,
      group: this.targetGroup,
      generation: 0,
      reasons: [],
      reason_generations: {},
      last_event_at: null,
      badge: null,
      health: { connection: 'not_started' },
    };
  }

  readEvents() {
    const state = readJson(this.eventsPath, this.defaults());
    if (state.version !== 1 || state.group !== this.targetGroup || !Number.isSafeInteger(state.generation) || state.generation < 0) {
      throw new Error('invalid_event_state');
    }
    if (!Array.isArray(state.reasons) || state.reasons.some(r => !REASONS.has(r))) {
      throw new Error('invalid_event_reasons');
    }
    if (state.reason_generations === undefined) {
      state.reason_generations = Object.fromEntries(state.reasons.map(r => [r, state.generation]));
    }
    return state;
  }

  readAck() {
    const ack = readJson(this.ackPath, { version: 1, group: this.targetGroup, generation: 0, acknowledged_at: null });
    if (ack.version !== 1 || ack.group !== this.targetGroup || !Number.isSafeInteger(ack.generation) || ack.generation < 0) {
      throw new Error('invalid_ack_state');
    }
    return ack;
  }

  mutate(fn) {
    return withLock(path.join(this.runtimeDir, 'events.lock'), () => {
      const state = this.readEvents();
      const value = fn(state);
      atomicJson(this.eventsPath, state);
      return value;
    });
  }

  updateHealth(patch) {
    const allowed = new Set([
      'connection', 'last_connected_at', 'last_subscribed_at', 'last_pong_at',
      'last_disconnect_at', 'disconnect_reason', 'visible', 'last_observed_at',
      'notice_received_at', 'consumer_callback_error',
    ]);
    for (const name of Object.keys(patch)) {
      if (!allowed.has(name)) throw new Error('unsupported_health_field');
    }
    return this.mutate(state => {
      Object.assign(state.health, patch);
      return structuredClone(state.health);
    });
  }

  addPending(state, reason) {
    if (!REASONS.has(reason)) throw new Error('invalid_reconcile_reason');
    const ack = this.readAck();
    if (ack.generation > state.generation) throw new Error('ack_ahead_of_events');
    state.generation += 1;
    state.reason_generations = Object.fromEntries(
      Object.entries(state.reason_generations).filter(([, gen]) => gen > ack.generation),
    );
    state.reason_generations[reason] = state.generation;
    state.reasons = Object.keys(state.reason_generations);
    state.last_event_at = this.timestamp();
    return { generation: state.generation, reason, group: this.targetGroup, event_at: state.last_event_at };
  }

  markPending(reason = 'manual_reconcile') {
    return this.mutate(state => this.addPending(state, reason));
  }

  markPendingOnce(reason, requestId) {
    if (!/^[a-f0-9]{64}$/.test(requestId ?? '')) throw new Error('invalid_reconcile_request_id');
    return this.mutate(state => {
      const entries = state.source_recheck_events ?? {};
      if (Object.hasOwn(entries, requestId)) {
        return { ...entries[requestId], already_recorded: true };
      }
      const event = this.addPending(state, reason);
      entries[requestId] = event;
      state.source_recheck_events = entries;
      return { ...event, already_recorded: false };
    });
  }

  observeUnread(message) {
    if (message.type !== 'unread' || message.conversation !== this.targetGroup) return null;
    if (message.visible !== true && message.visible !== false) return null;
    if (message.visible === true) {
      if (typeof message.at !== 'boolean' || (message.has_dot !== undefined && typeof message.has_dot !== 'boolean')) return null;
      const counted = Number.isSafeInteger(message.unread_count) && message.unread_count >= 0 && message.has_dot !== true;
      const dotOnly = message.unread_count === null && message.has_dot === true;
      if (!counted && !dotOnly) return null;
    }
    return this.mutate(state => {
      const previous = state.badge;
      state.health.last_observed_at = this.timestamp();
      state.health.visible = message.visible;
      if (message.visible === false) {
        state.badge = { visible: false, unread_count: null, has_dot: null, at: null };
        if (!previous) return this.addPending(state, 'first_connection_reconcile');
        return previous.visible === false ? null : this.addPending(state, 'visibility_gap');
      }
      const badge = { visible: true, unread_count: message.unread_count, has_dot: message.has_dot === true, at: message.at };
      state.badge = badge;
      if (!previous) return this.addPending(state, 'first_connection_reconcile');
      if (previous.visible !== true) return this.addPending(state, 'visibility_gap');
      const same = previous.visible === true
        && previous.unread_count === badge.unread_count
        && (previous.has_dot === true) === badge.has_dot
        && previous.at === badge.at;
      if (same || (badge.unread_count === 0 && !badge.has_dot && !badge.at)) return null;
      return this.addPending(state, 'unread_changed');
    });
  }

  status() {
    const state = this.readEvents();
    const ack = this.readAck();
    if (ack.generation > state.generation) throw new Error('ack_ahead_of_events');
    const pending = state.generation > ack.generation;
    const reasons = Object.entries(state.reason_generations)
      .filter(([, gen]) => gen > ack.generation)
      .map(([reason]) => reason);
    return {
      ...state,
      reasons,
      acknowledged_generation: ack.generation,
      acknowledged_at: ack.acknowledged_at,
      pending,
      reconcile_needed: pending && reasons.some(x => x !== 'unread_changed'),
    };
  }

  acknowledge(expectedGeneration) {
    if (!Number.isSafeInteger(expectedGeneration) || expectedGeneration < 0) throw new Error('invalid_expected_generation');
    return withLock(path.join(this.runtimeDir, 'ack.lock'), () => {
      const state = this.readEvents();
      const previous = this.readAck();
      if (expectedGeneration > state.generation) throw new Error('cannot_ack_future_generation');
      const next = {
        version: 1,
        group: this.targetGroup,
        generation: Math.max(previous.generation, expectedGeneration),
        acknowledged_at: this.timestamp(),
      };
      atomicJson(this.ackPath, next);
      return next;
    });
  }
}
