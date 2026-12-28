/** Independent application host. A local mutex permits exactly one supervisor per checkout. */
import { spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import {
  appendFileSync, closeSync, existsSync, lstatSync, openSync, readFileSync, renameSync,
  statSync, unlinkSync, writeFileSync,
} from "node:fs";
import { createServer } from "node:net";
import { get } from "node:http";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const data = join(root, "data", "nextgen");
const base = process.argv[2];
const instance = createHash("sha256").update(root.toLowerCase()).digest("hex").slice(0, 16);
const dataKey = createHash("sha256").update(data.replaceAll("\\", "/").toLowerCase()).digest("hex").slice(0,24);
const socket = "\\\\.\\pipe\\foresight-" + instance;
const logLimit = 1024 * 1024;
const jobs = new Map();
const faults = new Set();
const pending = new Map();
const marker = join(data, "active-protocol");
const pause = join(data, "paused");
let markerState;

// No inherited file handles: a long-lived child must rotate while it is running.
function logChunk(name, bytes) {
  const file = join(data, name);
  try {
    const info = lstatSync(file, {throwIfNoEntry: false});
    if (info && (!info.isFile() || info.nlink !== 1)) throw Error("unsafe log target");
    let size = info?.size ?? 0;
    while (bytes.length) {
      const count = Math.min(bytes.length, logLimit);
      if (size && size + count > logLimit) {
        renameSync(file, file + ".1");
        size = 0;
      }
      appendFileSync(file, bytes.subarray(0, count));
      size += count;
      bytes = bytes.subarray(count);
    }
    faults.delete(name);
  } catch {
    // Keep consuming both streams even when the volume is full or .1 is locked.
    faults.add(name);
  }
}

function event(kind, detail = {}) {
  const record = {at: new Date().toISOString(), pid: process.pid, kind, ...detail};
  logChunk("host.log", Buffer.from(JSON.stringify(record) + "\n"));
}

function readPause() {
  // existsSync also returns false on access errors. Only ENOENT rules out a pause.
  try {
    const info = lstatSync(pause, {throwIfNoEntry: false});
    if (info) return info.isFile() ? "paused" : "pause_invalid";
  } catch (e) {
    if (e.code !== "ENOENT") return "pause_read_error";
  }
}

function readMarker() {
  const paused = readPause();
  if (paused) return paused;
  try {
    const info = lstatSync(marker);
    if (!info.isFile() || info.size > 65536) return "invalid";
    const value = readFileSync(marker, "utf8");
    if (!/^\uFEFF?[ \t\r\n]*prospective-1[ \t\r\n]*$/.test(value)) return "invalid";
    return readPause() ?? "active";
  } catch (e) {
    return e.code === "ENOENT" ? "missing" : "read_error";
  }
}

// Windows readers can briefly prevent an atomic replacement. Retry only
// publication of the completed file, never any of the work it acknowledges.
const sleepCell = new Int32Array(new SharedArrayBuffer(4));
function publishState(part, path, name) {
  const delays = [8, 24, 48];
  for (let attempt = 0; ; attempt++) {
    try {
      renameSync(part, path);
      if (attempt) event("status_write_recovered", {name, retries: attempt});
      return;
    } catch (e) {
      if (attempt >= delays.length || !["EPERM", "EBUSY", "EACCES"].includes(e.code)) throw e;
      const current = lstatSync(path, {throwIfNoEntry: false});
      if (current && !current.isFile()) throw e;
      Atomics.wait(sleepCell, 0, 0, delays[attempt]);
    }
  }
}

function write(name, state) {
  const path = join(data, name);
  const part = path + "." + randomUUID() + ".part";
  let created = false;
  try {
    const fd = openSync(part, "wx");
    created = true;
    try { writeFileSync(fd, typeof state === "string" ? state : JSON.stringify(state)); }
    finally { closeSync(fd); }
    publishState(part, path, name);
    pending.delete(name);
  } catch (e) {
    if (created) {
      try { unlinkSync(part); } catch { /* leave an inaccessible temporary file alone */ }
    }
    if (!pending.has(name)) event("status_write_failed", {name, code: e.code});
    pending.set(name, state);
  }
}

let activeRelease;
function release() {
  const selector = join(data, "runtime.version");
  const version = existsSync(selector) ? readFileSync(selector, "ascii").trim() : "source";
  if (version === "source") {
    activeRelease = undefined;
    return {version};
  }
  if (!/^\d{8}-\d{6}$/.test(version)) throw Error("bad version");
  const directory = join(data, "releases", version);
  const exe = join(directory, "ForesightLab", "ForesightLab.exe");
  const manifest = JSON.parse(readFileSync(join(directory, "release.json"), "utf8"));
  if (manifest.version !== version || !/^[0-9a-f]{64}$/.test(manifest.sha256)) throw Error("bad release");
  const {size, mtimeMs, ctimeMs, ino} = statSync(exe);
  const key = [version, size, mtimeMs, ctimeMs, ino].join("/");
  if (activeRelease?.key !== key) {
    const digest = createHash("sha256").update(readFileSync(exe)).digest("hex");
    activeRelease = {key, digest, version, exe};
  }
  if (activeRelease.digest !== manifest.sha256) throw Error("bad release");
  return activeRelease;
}

function run(name, program, args, timeout, delay, version, port) {
  const prior = jobs.get(name);
  const started = performance.now();
  if (prior?.active || started < (prior?.due ?? 0)) return;
  const job = {active: true, started, due: started + delay, version, port};
  jobs.set(name, job);

  function complete(code, signal) {
    if (!job.active) return;
    job.active = false;
    job.failed = code !== 0 || name === "web";
    if (job.failed) job.due = performance.now() + (name === "web" ? 5000 : 60000);
    faults.delete(name + "_process");
    write(name + ".json", {
      at: new Date().toISOString(), state: job.failed ? "failed" : "idle", exit_code: code, version,
    });
    event("child_exit", {name, code, signal});
  }

  try {
    job.child = spawn(program, args, {
      cwd: root, windowsHide: true, shell: false, stdio: ["ignore", "pipe", "pipe"], timeout,
    });
  } catch (e) {
    complete(-1, e.code);
    return;
  }
  const child = job.child;
  // A failed kill can also emit "error". Only an actual exit or a failed spawn
  // releases ownership. A status/log error must never launch a second process.
  child.on("error", e => {
    if (!child.pid) return complete(-1, e.code);
    faults.add(name + "_process");
    event("child_error", {name, code: e.code});
  });
  child.once("exit", complete);
  const log = "host-" + name + ".log";
  for (const stream of [child.stdout, child.stderr]) {
    stream.on("data", chunk => logChunk(log, chunk));
    stream.on("error", () => faults.add(log));
  }
  event("child_start", {name, child: child.pid, version});
  write(name + ".json", {
    at: new Date().toISOString(), pid: child.pid, state: "checking", version, port,
    retrying: !!prior?.failed,
  });
}

const ports = [8765, 18765, 28765];
let offset = 0;
let probe;
let webAnswered = false;

function cancelProbe() {
  const active = probe;
  probe = undefined;
  if (active) {
    clearTimeout(active.deadline);
    active.request?.destroy();
  }
}

function stopWeb(job) {
  if (!job?.active || job.child.killed) return;
  try {
    if (!job.child.kill()) faults.add("web_process");
  } catch (e) {
    faults.add("web_process");
    event("child_error", {name: "web", code: e.code});
  }
}

function web(app) {
  if (probe) return;
  const job = jobs.get("web");
  const running = job?.active ? job : undefined;
  if (running && running.version !== app.version) {
    stopWeb(running);
    return;
  }
  let last;
  try { last = Number(readFileSync(join(data, "dashboard.port"), "ascii").trim()); }
  catch { last = undefined; }
  // An edited/stale port file must not redirect a probe meant for our own child.
  const port = running?.port ?? ports[(Math.max(0, ports.indexOf(last)) + offset) % ports.length];
  const current = {};
  probe = current;

  function finish(health, refused = false) {
    if (probe !== current) return;
    cancelProbe();
    if (!checkMarker() || (running && !running.active)) return;
    const detail = {at: new Date().toISOString(), pid: running?.child.pid, port, version: app.version};
    if (health) {
      // "degraded" is a live dashboard reporting a business fault. Keep it available.
      webAnswered = true;
      offset = 0;
      if (running) running.failures = 0;
      if (last !== port) write("dashboard.port", String(port));
      write("web.json", {...detail, state: "running", health});
      return;
    }
    write("web.json", {...detail, state: "failed"});
    if (running) {
      if (performance.now() - running.started > 45000) {
        running.failures = (running.failures ?? 0) + 1;
        if (running.failures >= 3) {
          event("unresponsive", {name: "web", port});
          stopWeb(running);
          running.failures = 0;
        }
      }
      return;
    }
    if (!refused) {
      offset = (offset + 1) % ports.length;
      return;
    }
    const flags = ["--port", String(port)];
    const command = app.exe ? [app.exe, ["web", ...flags]] :
      [join(root, ".venv", "Scripts", "python.exe"),
        ["-I", "-X", "utf8", join(root, "scripts", "web_server.py"), ...flags]];
    if (checkMarker()) run("web", ...command, 0, 5000, app.version, port);
  }

  // Bound the entire exchange, including peers that trickle data forever.
  current.deadline = setTimeout(() => finish(), 3500);
  current.deadline.unref();
  try {
    current.request = get({hostname: "127.0.0.1", port, path: "/api/health", agent: false}, res => {
      res.once("error", () => finish());
      res.once("aborted", () => finish());
      if (res.statusCode !== 200 || res.headers["x-foresight"] !== "private-v2"
          || res.headers["x-foresight-instance"] !== dataKey) return finish();
      const chunks = [];
      let length = 0;
      res.on("data", chunk => {
        length += chunk.length;
        if (length > 65536) return finish();
        chunks.push(chunk);
      });
      res.once("end", () => {
        let status;
        try { status = JSON.parse(Buffer.concat(chunks).toString("utf8"))?.status; }
        catch { return finish(); }
        finish(status === "ok" || status === "degraded" ? status : undefined);
      });
    });
    current.request.once("error", e => finish(undefined, e.code === "ECONNREFUSED"));
  } catch {
    finish();
  }
}

function snapshot(running, version) {
  // Only a successful atomic write can expose this heartbeat. An older
  // failed attempt to write this same file is then no longer outstanding.
  const problems = [...faults, ...[...pending.keys()].filter(name => name !== "supervisor.json")];
  if (markerState !== "active" && markerState !== "paused") problems.push("marker_" + markerState);
  write("supervisor.json", {
    pid: process.pid, at: new Date().toISOString(), running, version,
    marker: markerState, faults: problems,
  });
}

function watchdog(markerFault = false) {
  // Expedite one check after a healthy interval. Never replace a live child
  // or bypass failure backoff, even if the marker keeps changing.
  const prior = jobs.get("watchdog");
  if (markerFault && prior && !prior.markerFault && !prior.failed) prior.due = 0;
  run("watchdog", base, ["-I", "-S", "-X", "utf8", "-u", join(root, "scripts", "watchdog.py"),
      "--json", "--check-host", "--max-age-seconds", "1200", "--max-success-age-seconds", "10800",
      "--alert-dir", join(data, "alerts")], 60000, 180000, "stdlib");
  const current = jobs.get("watchdog");
  if (current !== prior) current.markerFault = markerFault;
}

let mutex, timer, started;
function checkMarker() {
  const previous = markerState;
  markerState = readMarker();
  if (markerState === "active") {
    if (previous && previous !== markerState) event("marker_restored");
    return true;
  }
  cancelProbe();
  if (markerState === "paused") {
    if (previous !== markerState) event("disabled");
    stopWeb(jobs.get("web"));
    snapshot(false);
    if (![...jobs.values()].some(x => x.active)) {
      clearInterval(timer);
      mutex.close();
    }
  } else {
    // Keep the mutex, children and five-second timer. Publish before the independent check.
    if (previous !== markerState) event("marker_fault", {marker: markerState});
    snapshot(false);
    watchdog(true);
  }
  return false;
}

function check() {
  for (const [name, state] of pending) {
    if (name !== "supervisor.json") write(name, state);
  }
  if (!checkMarker()) return;
  let app;
  try {
    app = release();
    const program = app.exe || join(root, ".venv", "Scripts", "python.exe");
    const service = ["-I", "-X", "utf8", "-u", join(root, "scripts", "service.py"), "--no-dashboard"];
    // Release validation and each launch can take time. Do not reuse an earlier approval.
    if (!checkMarker()) return;
    run("worker", program, [...(app.exe ? ["cycle"] : service), "--seconds", "210"],
        3000000, 120000, app.version);
    if (!checkMarker()) return;
    run("verifier", program, [...(app.exe ? ["urgent"] : [...service, "--urgent"]), "--seconds", "40"],
        180000, 60000, app.version);
    if (!checkMarker()) return;
    web(app);
    if (markerState !== "active") return;
    snapshot(true, app.version);
  } catch (e) {
    cancelProbe();
    event("runtime_failure", {code: e.code || "invalid_release"});
    snapshot(false);
    app = undefined;
  }
  // Allow a cold dashboard and first verifier round to produce real evidence.
  // A broken selected release must not prevent the independent check.
  if (!app || (webAnswered && !jobs.get("verifier")?.active) || performance.now() - started >= 45000) {
    watchdog();
  }
}

export function start() {
  mutex = createServer(stream => stream.end());
  mutex.on("error", e => {
    if (e.code !== "EADDRINUSE") event("host_failure", {code: e.code});
    process.exitCode = e.code === "EADDRINUSE" ? 0 : 1;
  });
  mutex.listen(socket, () => {
    event("ready");
    started = performance.now();
    timer = setInterval(check, 5000);
    check();
  });
}

if (import.meta.main ?? (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url))) {
  if (process.platform !== "win32" || !base || !existsSync(base)) {
    throw Error("Expected an independent Windows Python interpreter");
  }
  start();
}
