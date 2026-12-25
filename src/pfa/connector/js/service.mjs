// Event-driven connector supervisor: WS listener + 30m fallback reconcile + isolated worker spawn.
import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { EventStore, UnreadEventReceiver } from './receiver.mjs';

const runtime = process.env.PFA_RUNTIME_DIR;
const targetGroup = process.env.PFA_TARGET_GROUP;
const pythonBin = process.env.PFA_PYTHON_BIN || 'python3';
const fallbackMinutes = Number(process.env.PFA_FALLBACK_RECONCILE_MINUTES || 30);

if (!runtime || !targetGroup) {
  console.error('PFA_RUNTIME_DIR and PFA_TARGET_GROUP are required');
  process.exit(2);
}

const store = new EventStore(runtime, { targetGroup });
const statusPath = path.join(runtime, 'service_status.json');
const pidPath = path.join(runtime, 'service.pid');

if (fs.existsSync(pidPath)) {
  const previous = Number(fs.readFileSync(pidPath, 'utf8'));
  if (Number.isSafeInteger(previous) && previous > 0) {
    try {
      process.kill(previous, 0);
      throw new Error('service_already_running');
    } catch (err) {
      if (err.code !== 'ESRCH') throw err;
    }
  }
}
fs.writeFileSync(pidPath, String(process.pid), { mode: 0o600 });

let child = null;
let timer = null;
let stopped = false;
let retry = 0;

function writeStatus(value) {
  const tmp = `${statusPath}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify({ at: new Date().toISOString(), ...value }, null, 2) + '\n', { mode: 0o600 });
  fs.renameSync(tmp, statusPath);
}

function schedule(delay = 1500) {
  if (stopped || child || timer) return;
  timer = setTimeout(() => {
    timer = null;
    consume();
  }, delay);
}

function consume() {
  if (stopped || child || !store.status().pending) return;
  const pending = store.status();
  const generation = pending.generation;
  writeStatus({ state: 'reading_and_analyzing', generation });

  const env = {
    PATH: process.env.PATH,
    HOME: process.env.HOME,
    LANG: process.env.LANG ?? 'en_US.UTF-8',
    PFA_RUNTIME_DIR: runtime,
    PFA_TARGET_GROUP: targetGroup,
  };
  for (const key of ['PYTHONPATH', 'PFA_CONFIG_FILE', 'PFA_IM_API_KEY_FILE', 'PFA_READ_SLOT_DIR']) {
    if (process.env[key]) env[key] = process.env[key];
  }

  child = spawn(pythonBin, ['-m', 'pfa.cli', 'sync-group', '--group', targetGroup, '--generation', String(generation)], {
    env,
    detached: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let output = '';
  child.stdout.on('data', chunk => {
    output = (output + chunk.toString()).slice(-32768);
  });
  child.on('close', code => {
    child = null;
    if (stopped) return;
    let result;
    try {
      result = JSON.parse(output.trim().split('\n').at(-1));
    } catch {
      result = { ok: false, error: 'worker_output_invalid' };
    }
    if (code === 0 && result.ok && (result.awaiting_body || result.pending)) {
      retry = 0;
      const pollSec = Math.min(60, Math.max(5, Number(result.next_poll_seconds || 10)));
      writeStatus({ state: 'awaiting_remote_body', generation, next_poll_seconds: pollSec });
      schedule(pollSec * 1000);
      return;
    }
    if (code === 0 && result.ok) {
      retry = 0;
      store.acknowledge(generation);
      writeStatus({ state: 'watching', generation, result });
      if (store.status().pending) schedule();
    } else {
      retry += 1;
      writeStatus({ state: 'processing_failed_pending_retained', generation, result, retry });
      if (retry <= 3) schedule(Math.min(300000, 30000 * 2 ** (retry - 1)));
    }
  });
}

const receiver = new UnreadEventReceiver({ store, onPending: () => schedule() });
const compensate = setInterval(() => receiver.requestReconcile('scheduled_reconcile'), fallbackMinutes * 60 * 1000);

function stop() {
  if (stopped) return;
  stopped = true;
  if (timer) clearTimeout(timer);
  clearInterval(compensate);
  receiver.stop();
  if (child?.pid) {
    try { process.kill(-child.pid, 'SIGTERM'); } catch {}
  }
  writeStatus({ state: 'stopped' });
  try { fs.unlinkSync(pidPath); } catch {}
  process.exit(0);
}

process.on('SIGTERM', stop);
process.on('SIGINT', stop);
receiver.start();
writeStatus({ state: 'connecting', mode: 'event_triggered', chat_send_enabled: false });
