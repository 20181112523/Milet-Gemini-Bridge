import assert from "node:assert/strict";

// Reload the background module without its globals, preserving only storage.session.
const previous = { chrome: globalThis.chrome, browser: globalThis.browser };
const sender = {
  id: "test", frameId: 0, url: "https://gemini.google.com/app/new",
  tab: { id: 42, windowId: 7 },
};
const session = {};
const events = {};
const listener = (name) => ({ addListener(fn) { events[name] = fn; } });
const focused = [];
const created = [];
const native = [];
let os = "win";
let nativeSent = true;
let permission = "granted";
const ext = {
  runtime: {
    id: sender.id,
    getURL: (path) => path,
    getPlatformInfo: async () => ({ os }),
    onMessage: listener("message"),
    sendNativeMessage(host, request, cb) {
      native.push(request);
      cb({ v: 1, ok: true, data: { sent: nativeSent, backend: "osascript" } });
    },
  },
  storage: { session: {
    set: async (data) => Object.assign(session, data),
    get: async (id) => ({ [id]: session[id] }),
    remove: async (id) => { delete session[id]; },
  } },
  notifications: {
    getPermissionLevel: (cb) => cb(permission),
    create(id, options, cb) { created.push(id); cb(id); },
    clear: async () => true,
    onClicked: listener("click"),
    onClosed: listener("close"),
  },
  tabs: {
    async update(id, options) {
      focused.push([id, options]);
      return { windowId: 9 }; // The tab has since moved to another window.
    },
  },
  windows: { update: async (id, options) => focused.push([id, options]) },
};

async function notify() {
  const reply = await new Promise((resolve) => events.message({
    channel: "gemini-bridge-v1", op: "notify.completion", title: "Done", message: "Private chat",
  }, sender, resolve));
  assert.equal(reply.ok, true);
  return reply.data;
}

try {
  globalThis.chrome = ext;
  globalThis.browser = undefined;
  await import("./src/background.js?first");
  const first = await notify();
  assert.equal(first.notified, true);
  assert.deepEqual(session[first.id], { tabId: 42, windowId: 7 });
  assert.equal(native.length, 0);
  await import("./src/background.js?restarted");
  await events.click(first.id);
  assert.deepEqual(focused, [[42, { active: true }], [9, { focused: true }]]);
  assert.deepEqual(session, {});

  os = "mac";
  assert.equal((await notify()).backend, "osascript");
  assert.equal(native[0].op, "notify.send");
  assert.equal(created.length, 1);
  nativeSent = false;
  const fallback = await notify();
  assert.equal(created[1], fallback.id);
  await events.close(fallback.id);
  assert.deepEqual(session, {});
  permission = "denied";
  assert.equal((await notify()).denied, true);
  assert.equal(created.length, 2);

  os = "linux";
  globalThis.browser = ext;
  globalThis.chrome = undefined;
  ext.notifications.getPermissionLevel = async () => "granted";
  ext.notifications.create = async (id) => { created.push(id); return id; };
  await import("./src/background.js?firefox");
  const firefox = await notify();
  assert.equal(created[2], firefox.id);
  await events.close(firefox.id);
  ext.notifications.create = async () => { throw new Error("delivery failed"); };
  assert.equal((await notify()).notified, false);
  assert.deepEqual(session, {});
} finally {
  Object.assign(globalThis, previous);
}
