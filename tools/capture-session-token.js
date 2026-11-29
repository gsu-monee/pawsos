// Capture the session credentials from a live browser tab.
//
// Run through ego-browser, which owns the browser:
//
//   make token                  # creates a space, opens the game, captures .env
//
// No space id is needed. The script creates its own TaskSpace and Page, installs
// the hook *before* navigating (which is the only ordering that matters -- see
// below), and writes the credentials when the login handshake goes past.
//
// Why it is written this way
// -------------------------
// The client logs in over a WebSocket. MSG_LOGIN (120) carries
// `<user> <token> <clientVersion> <flag>` and MSG_INIT (1) carries
// `device=<32 hex>`. Both leave the page through `WebSocket.prototype.send`, so
// the credentials can be read on the way out without touching the network stack
// or making anyone hunt through DevTools.
//
// The hook is installed twice on purpose:
//
//   1. `Page.addScriptToEvaluateOnNewDocument` BEFORE `goto()`. This is what
//      makes the whole thing work unattended: the hook exists before the first
//      frame of the bundle runs, so the login that the fresh load performs is
//      already being recorded. Waiting for a tab to be logged in first does not
//      work, because the handshake has been and gone by then.
//   2. `page.evaluate()` immediately, which covers a Page that was already
//      loaded and navigated (break-glass cases: the user reloaded by hand).
//
// Frames are decoded by walking the varint-prefixed fields rather than by regex.
// The envelope carries a session string between the message type and the typed
// body: skip it and every field shifts by one, so `user` reads as the session id
// and `token` as the client version. That produced a plausible, wrong token
// written to disk before the synthetic-frame test caught it.
//
// Nothing containing the token is ever printed: stdout gets a redaction, the
// file gets the value, mode 0600. This script holds no secrets itself.

const fs = await import("node:fs/promises");
const path = await import("node:path");

// ego-browser forwards neither argv nor the environment to the script
// (`process.argv` holds only the runtime path), so inputs arrive in a JSON file
// named by a global the caller sets. `make token` writes one; by hand:
//
//   ego-browser nodejs -e "globalThis.GAME_TOKEN_CONFIG='<path>'; $(cat tools/capture-session-token.js)"
//
// All keys are optional:
//   out          where to write .env      (default: ./.env)
//   spaceId      reuse an existing space  (default: create one)
//   pageLabel    page within that space   (default: p1)
//   gameUrl      origin to open (default: GAME_HOST from the environment)
//   timeoutMs    how long to wait for the handshake (default 120000)
//   keepSpace    leave the space open for the user (default false)
const cfgPath = globalThis.GAME_TOKEN_CONFIG || process.argv[2] || null;
let cfg = {};
if (cfgPath) {
  try {
    cfg = JSON.parse(await fs.readFile(cfgPath, "utf8"));
  } catch (e) {
    console.error(`cannot read config ${cfgPath}: ${e.message}`);
    process.exit(2);
  }
} else if (typeof globalThis.GAME_TOKEN_OPTIONS === "object") {
  cfg = globalThis.GAME_TOKEN_OPTIONS;
}

const OUT = cfg.out || path.resolve(".env");

// ego-browser forwards no environment, so GAME_HOST has to come from the
// config, the (unused) global, or the repo's .env. There is no built-in default
// origin: the repo does not name the target.
async function resolveOrigin() {
  if (cfg.gameUrl) return cfg.gameUrl;
  if (globalThis.GAME_HOST) return globalThis.GAME_HOST;
  const envPath = path.resolve(path.dirname(OUT), ".env");
  try {
    const text = await fs.readFile(envPath, "utf8");
    for (const line of text.split("\n")) {
      const m = /^\s*GAME_HOST\s*=\s*(.+?)\s*$/.exec(line);
      if (m) return m[1].replace(/^['"]|['"]$/g, "");
    }
  } catch {}
  return "";
}

const origin = await resolveOrigin();
if (!origin) {
  console.error(
    "No origin to open. Set GAME_HOST in .env, or pass\n" +
      '  {"gameUrl":"https://example.com/"} in the config,\n' +
      "or run with HOST=https://example.com (make token HOST=...).",
  );
  process.exit(2);
}
const TIMEOUT = Number(cfg.timeoutMs || 120000);
const KEEP = Boolean(cfg.keepSpace);

const MSG_INIT = 1;
const MSG_LOGIN = 120;

// --- browser side: record outbound frames ------------------------------------
const HOOK = `(() => {
  if (window.__gameCapture) return "already";
  window.__gameCapture = { frames: [], errors: [] };
  const Native = window.WebSocket;
  if (!Native) { window.__gameCapture.errors.push("no WebSocket"); return "no ws"; }
  const toBytes = (data) => {
    try {
      if (typeof data === "string") return Array.from(new TextEncoder().encode(data));
      if (data instanceof ArrayBuffer) return Array.from(new Uint8Array(data));
      if (ArrayBuffer.isView(data))
        return Array.from(new Uint8Array(data.buffer, data.byteOffset, data.byteLength));
      return null;
    } catch (e) { return null; }
  };
  const orig = Native.prototype.send;
  Native.prototype.send = function (data) {
    try {
      const b = toBytes(data);
      if (b && window.__gameCapture.frames.length < 4000)
        window.__gameCapture.frames.push({ t: Date.now(), u: this.url || "", b: b });
    } catch (e) { window.__gameCapture.errors.push(String(e)); }
    return orig.apply(this, arguments);
  };
  return "installed";
})()`;

// --- open (or reuse) a space, with the hook armed before navigation ----------
let task;
if (cfg.spaceId) {
  task = await taskSpace(cfg.spaceId);
} else {
  task = await taskSpace("session token");
}
// task.page(label) is ALWAYS truthy, even for a label that does not exist, so
// `task.page(x) || await task.newPage()` never creates anything: it hands back a
// handle and the next evaluate lands on whatever tab is there (in practice
// chrome://new-tab-page, which then times out). The documented check is to list
// the managed Pages and only navigate a real one.
const pageLabel = cfg.pageLabel || "p1";
let page = (await task.pages()).find((p) => p.label === pageLabel);
if (!page) page = await task.newPage();

console.log(`space ${task.spaceId}, page ${page.label}`);

await page.cdp("Page.addScriptToEvaluateOnNewDocument", { source: HOOK });

const url = await page.url().catch(() => "");
const navigable = !url || url === "about:blank" || !/^https?:/.test(url);
if (navigable) {
  await page.goto(origin, { timeout: 60000 });
} else {
  // Already on the game: the hook must exist before the handshake, so reload.
  await page.reload({ timeout: 60000 });
}
console.log(`loaded ${await page.url()}`);

// --- the page signs itself in ------------------------------------------------
//
// No credentials are typed here on purpose. The client is a canvas app with no
// DOM login form (verified: zero visible <input> elements) and it restores its
// own session on load -- MSG_LOGIN (120) goes out unprompted. An earlier
// revision tried to fill a username/password form; that code could never run.
console.log("waiting for the client's own login handshake");

// --- wait for the handshake --------------------------------------------------
const captured = await page.evaluate(
  async (ms) => {
    const cap = window.__gameCapture;
    if (!cap) return { frames: [], errors: ["capture missing"] };
    const deadline = Date.now() + ms;
    const hasLogin = () =>
      cap.frames.some((f) => {
        try {
          let i = 1, v = 0;
          for (let k = 0; k < 5; k++) { const x = f.b[i++]; v = ((v << 7) | (x & 127)) >>> 0; if (!(x & 128)) break; }
          return f.b[i] === 120;
        } catch (e) { return false; }
      });
    while (Date.now() < deadline && !hasLogin()) {
      await new Promise((r) => setTimeout(r, 250));
    }
    return { frames: cap.frames, errors: cap.errors, sawLogin: hasLogin() };
  },
  TIMEOUT,
);

console.log(`frames captured: ${captured.frames.length}` +
  (captured.errors.length ? `, page errors: ${JSON.stringify(captured.errors)}` : ""));

// --- decode in node ---------------------------------------------------------
function Reader(bytes) {
  this.d = bytes;
  this.p = 0;
}
Reader.prototype.u8 = function () {
  return this.d[this.p++];
};
Reader.prototype.uvar = function () {
  let v = 0;
  for (let i = 0; i < 5; i++) {
    const b = this.d[this.p++];
    if (b === undefined) return null;
    v = ((v << 7) | (b & 127)) >>> 0;
    if (!(b & 128)) return v;
  }
  return v;
};
Reader.prototype.str = function () {
  const n = this.uvar();
  if (n === null || n > 4096 || this.p + n > this.d.length) return null;
  const raw = this.d.slice(this.p, this.p + n);
  this.p += n;
  return Buffer.from(raw).toString("utf8");
};

const found = {};
for (const f of captured.frames) {
  try {
    const r = new Reader(f.b);
    r.u8(); // encoding byte
    r.uvar(); // request id
    const mt = r.u8();
    if (mt !== MSG_INIT && mt !== MSG_LOGIN) continue;
    r.str(); // session id -- MUST be consumed, see the header note
    const body = new Reader(f.b.slice(r.p));
    if (mt === MSG_INIT) {
      const ver = body.str();
      const vars = body.str() || "";
      const m = /device=([0-9a-fA-F]{8,64})/.exec(vars);
      if (m) found.device = m[1];
      if (ver) found.version = ver;
    } else {
      const user = body.str();
      const token = body.str();
      const version = body.str();
      if (user) found.user = user;
      if (token) found.token = token;
      if (version) found.version = version;
    }
  } catch {
    continue;
  }
}

if (!found.token) {
  // Non-zero exit, and no file written: a half-filled .env looks like success
  // and then fails later as an opaque `login status != 7000`.
  console.error(
    "\nNo login frame seen. The client sends MSG_LOGIN on load, so this usually\n" +
      "means the bundle did not finish starting (slow network, or the page is\n" +
      "showing an error). Re-run with KEEP=1 to leave the window open and watch\n" +
      "it. Nothing was written.",
  );
  if (KEEP) console.log(`space ${task.spaceId} left open`);
  else await task.finish({ keep: [page.label] });
  process.exit(1);
}

// --- write .env, never echoing the secret -----------------------------------
const abs = path.resolve(OUT);
await fs.mkdir(path.dirname(abs), { recursive: true });

let existing = "";
try {
  existing = await fs.readFile(abs, "utf8");
} catch {
  existing = "";
}

const setKey = (text, key, value) => {
  if (value === undefined || value === "") return text;
  const line = `${key}=${value}`;
  const re = new RegExp(`^${key}=.*$`, "m");
  if (re.test(text)) return text.replace(re, line);
  return (text.endsWith("\n") || text === "" ? text : text + "\n") + line + "\n";
};

let out = existing;
if (!out.trim()) {
  try {
    out = await fs.readFile(path.join(path.dirname(abs), ".env.example"), "utf8");
  } catch {
    out = "";
  }
}
// Persist the origin too, otherwise the next run has no host: the file was
// seeded from .env.example, whose GAME_HOST is deliberately blank.
out = setKey(out, "GAME_HOST", origin.replace(/\/$/, ""));
out = setKey(out, "GAME_USER", found.user);
out = setKey(out, "GAME_TOKEN", found.token);
out = setKey(out, "GAME_DEVICE", found.device);

await fs.writeFile(abs, out, { mode: 0o600 });
await fs.chmod(abs, 0o600);

const redact = (v) => (v ? `${v.slice(0, 4)}... (${v.length} chars)` : "absent");
console.log(`\nwrote ${abs}`);
console.log(`  GAME_USER   ${found.user ?? "(not seen)"}`);
console.log(`  GAME_TOKEN  ${redact(found.token)}`);
console.log(`  GAME_DEVICE ${found.device ?? "(not seen; tools will generate one)"}`);
console.log(`  mode          0600`);

if (KEEP) console.log(`\nspace ${task.spaceId} left open (page ${page.label})`);
else await task.finish({ keep: [] });
