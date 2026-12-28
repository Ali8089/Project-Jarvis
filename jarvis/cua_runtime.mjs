// Jarvis's program runner for computer use (the cua_run_code tool).
// The model writes a short TypeScript program against a `cua` object, the way
// DeepSeek V4.1-Flash-1214 was trained to. Every cua call is sent back to Jarvis
// (Python), which runs it through its own desktop steps and safety checks, so a
// program can never press Send or Delete without the owner's approval.
//
// Protocol (JSON lines): Jarvis -> {"program": "<code>"}; runtime -> {"rpc": n,
// "method": "...", "args": [...]}; Jarvis -> {"rpc": n, "result": ...} or
// {"rpc": n, "error": "..."}; runtime -> {"done": true, "output": "...", "error": "..."}.
import { stripTypeScriptTypes } from "node:module";
import { createInterface } from "node:readline";
import { inspect as nodeInspect } from "node:util";

const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const pending = new Map();
let nextId = 1;
let out = [];

function send(obj) { process.stdout.write(JSON.stringify(obj) + "\n"); }

// What each action really did (which control got the keys, what the click hit) is added
// to the output, so a program that only prints "done" still shows where its input went.
const ACTS = new Set(["click", "pressKey", "typeText", "scroll", "drag", "invoke", "setValue", "close", "activate", "launch"]);
let acts = [];

function rpc(method, ...args) {
  const id = nextId++;
  send({ rpc: id, method, args });
  const p = new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
  if (!ACTS.has(method)) return p;
  const note = (r) => {
    const last = String(r ?? "").trim().split("\n").filter(Boolean).pop() || "";
    acts.push(`${method} -> ${last.slice(0, 160)}`);
    return r;
  };
  return p.then(note, (e) => { note("ERROR " + ((e && e.message) || e)); throw e; });
}

class CuaError extends Error {}

// One app/window, chosen by part of its title (Jarvis works window by window).
class Target {
  constructor(selector) { this.selector = selector; }
  get name() { return this.selector; }
  launch() { return rpc("launch", this.selector); }
  activate() { return rpc("activate", this.selector); }
  getWindows() { return rpc("getWindows", this.selector).then((ws) => ws.map((w) => new Target(w))); }
  getWindow(title) { return new Target(title || this.selector); }
  getAccessibilityTree(options = {}) { return rpc("getAccessibilityTree", this.selector, options); }
  getScreenshot() { return rpc("getScreenshot", this.selector); }
  invoke(id) { return rpc("invoke", this.selector, id); }
  setValue(id, text) { return rpc("setValue", this.selector, id, text); }
  // target: an element id/name from the accessibility tree, or [x, y] from 0 to 999 on the latest screenshot
  click(target, options = {}) { return rpc("click", this.selector, target, options); }
  typeText(text) { return rpc("typeText", this.selector, text); }
  paste(text) { return rpc("typeText", this.selector, text); }
  pressKey(key, modifiers = [], options = {}) { return rpc("pressKey", this.selector, key, modifiers, options); }
  scroll(direction = "down", amount = 3) { return rpc("scroll", this.selector, direction, amount); }
  // drag the mouse with the left button held along [x, y] points, 0-1000 across the window (drawing, sliders)
  drag(points) { return rpc("drag", this.selector, points); }
  close() { return rpc("close", this.selector); }
}

const cua = {
  listApps: () => rpc("listApps"),
  findApps: (query) => rpc("listApps").then((a) => a.filter((t) => !query || t.toLowerCase().includes(String(query).toLowerCase()))),
  getState: async () => ({ apps: await rpc("listApps"), browsers: [] }),
  getApp: (selector) => new Target(String(selector)),
  getActionSchema: () => ({ note: "methods: listApps, getApp(name).{launch, activate, getAccessibilityTree, getScreenshot, invoke, setValue, click, typeText, pressKey, scroll, drag, close}" }),
};

function inspect(...values) {
  out.push(values.map((v) => (typeof v === "string" ? v : nodeInspect(v, { depth: 4, breakLength: 120 }))).join(" "));
}

async function run(code) {
  out = [];
  acts = [];
  let error = "";
  try {
    const js = stripTypeScriptTypes(code, { mode: "strip" });
    const fn = new AsyncFunction("cua", "inspect", "console", js);
    const result = await fn(cua, inspect, { log: inspect, error: inspect, warn: inspect });
    if (result !== undefined) inspect(result);
  } catch (e) {
    error = String((e && e.message) || e);
  }
  if (acts.length) {
    const shown = acts.length > 8 ? [`(${acts.length - 8} earlier actions)`, ...acts.slice(-8)] : acts;
    out.push("what each action did:\n" + shown.map((a) => "  " + a).join("\n"));
  }
  send({ done: true, output: out.join("\n").slice(0, 12000), error });
}

const rl = createInterface({ input: process.stdin });
rl.on("line", (line) => {
  let msg;
  try { msg = JSON.parse(line); } catch { return; }
  if (msg.program !== undefined) { run(String(msg.program)); return; }
  const p = pending.get(msg.rpc);
  if (!p) return;
  pending.delete(msg.rpc);
  if (msg.error) p.reject(new CuaError(msg.error)); else p.resolve(msg.result);
});
rl.on("close", () => process.exit(0));
