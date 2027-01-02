// Jarvis <-> Ego lite bridge. Run by `ego-browser nodejs`; holds ONE task space
// for as long as Jarvis needs it and takes commands over a local socket, so each
// browser step costs milliseconds instead of a new process.
// Config comes from globalThis.EGO_CFG = {space, portFile} set in the -e line.
const net = await import("node:net");
const fs = await import("node:fs");
const { space, portFile } = globalThis.EGO_CFG;

let task = null;
let cur = "p1";

async function open() {
  const entry = (await listTaskSpaces()).find((s) => s.name === space);
  task = !entry ? await createTaskSpace(space)
    : entry.ownership === "user" ? await claimTaskSpace(space)
    : entry.ownership === "agentDelegatedToUser" ? await takeOverTaskSpace(space)
    : await useTaskSpace(space);
  const tabs = await task.tabs();
  const mine = tabs.filter((t) => t.label);
  if (!mine.some((t) => t.label === cur)) cur = mine.length ? mine[0].label : (await task.newPage()).label;
}

const page = () => task.page(cur);
// an empty tab is never handed to the user
const isBlank = (t) => !t.url || /^(about:blank|chrome:\/\/newtab|ego:\/\/newtab|chrome:\/\/new-tab-page)/.test(t.url) || t.title === "New Tab";

// The page's visible text, with headings marked "#", "##"... (Jarvis finds parts by heading)
const READ_TEXT = `(() => {
  const t = document.body ? document.body.innerText : "";
  let out = "", pos = 0;
  for (const h of document.querySelectorAll("h1,h2,h3,h4,h5,h6")) {
    const s = (h.innerText || "").trim();
    if (!s) continue;
    const i = t.indexOf(s, pos);
    if (i < 0) continue;
    out += t.slice(pos, i) + "\\n" + "#".repeat(+h.tagName[1]) + " ";
    pos = i;
  }
  return out + t.slice(pos);
})()`;

const ops = {
  async goto({ url, timeout, until }) { await page().goto(url, until ? { timeout, waitUntil: until } : { timeout }); return "opened " + (await page().title()); },
  async title() { return await page().title(); },
  async url() { return await page().url(); },
  async snapshot({ full }) { return await page().snapshot(full ? { scope: "full_page" } : undefined); },
  async click({ sel, timeout }) { await page().click(sel, { timeout, label: "Jarvis click" }); return "clicked"; },
  async fill({ sel, text, timeout }) { await page().fill(sel, text, { timeout }); return "filled"; },
  async type({ sel, text, timeout }) {
    await page().click(sel, { timeout, label: "Jarvis type" });
    await page().keyboard.type(text);
    return "typed";
  },
  async press({ key }) { await page().keyboard.press(key); return "pressed " + key; },
  async select({ sel, values, timeout }) { await page().selectOption(sel, values, { timeout }); return "selected"; },
  async evaluate({ script }) {
    const v = await page().evaluate(script);
    return JSON.stringify(v === undefined ? null : v);
  },
  async back({ timeout }) {
    await page().evaluate("history.back()");
    try { await page().waitForLoadState("domcontentloaded", { timeout }); } catch (e) { /* same-page history */ }
    return "back";
  },
  async waitLoad({ state, timeout }) { await page().waitForLoadState(state || "domcontentloaded", { timeout }); return "loaded"; },
  async waitText({ text, timeout }) {  // the page's visible words: a selector stops at the first match, often a hidden one
    const seen = `(document.body ? document.body.innerText : "").toLowerCase().includes(${JSON.stringify(text.toLowerCase())})`;
    for (const end = Date.now() + timeout; ;) {
      try { if (await page().evaluate(seen)) return "found"; } catch (e) { /* the page is changing */ }
      if (Date.now() > end) throw new Error(`'${text}' did not show within ${timeout} ms`);
      await new Promise((r) => setTimeout(r, 100));
    }
  },
  async readText() { return await page().evaluate(READ_TEXT); },
  async upload({ sel, files, timeout }) {
    // a file <input> takes the files directly; a button that opens the file picker gets them through it
    try { await page().setInputFiles(sel || "input[type=file]", files); return "attached"; }
    catch (e) {
      if (!sel) throw e;
      const chooser = page().waitForFileChooser({ timeout: timeout || 8000 });
      await page().click(sel, { timeout, label: "Jarvis upload" });
      await (await chooser).setFiles(files);
      return "attached";
    }
  },
  async readUrl({ url, timeout }) {
    // read another address in a page of its own, leaving the current one alone
    const p = await task.newPage();
    try { await p.goto(url, { timeout }); return await p.evaluate(READ_TEXT); }
    finally { await p.close(); }
  },
  async tabs() {
    return (await task.tabs()).map((t) => ({ tabId: t.label || t.targetId, title: t.title || "", url: t.url || "",
                                            active: t.label === cur, user: t.openedBy === "unknown" }));
  },
  async newPage() { cur = (await task.newPage()).label; return cur; },
  async switchTab({ tab }) {
    if (!(await task.tabs()).some((t) => t.label === tab)) throw new Error("no tab " + tab);
    cur = tab; return "switched";
  },
  async closeTab({ tab }) {
    const label = tab || cur;
    const t = (await task.tabs()).find((x) => x.label === label);
    if (!t) throw new Error("no tab " + label);
    if (t.openedBy === "unknown") throw new Error("that tab is the user's own: only close it if they asked");
    await task.page(label).close();
    if (label === cur) {
      const left = (await task.tabs()).filter((x) => x.label);
      cur = left.length ? left[0].label : (await task.newPage()).label;
    }
    return "closed";
  },
  async handOff() { await task.handOff(); return "handed to the user"; },
  // the owner's own tabs (Ego lists them as the user's spaces)
  async userTabs() {
    return (await listTaskSpaces()).filter((s) => s.ownership === "user")
      .map((s) => ({ id: s.id, titles: s.recentTabTitles || [] }));
  },
  // only when the owner asks for a tab they already have open: work in it (handed back at the end)
  async useUserTab({ title }) {
    const want = String(title || "").toLowerCase();
    const spaces = (await listTaskSpaces()).filter((s) => s.ownership === "user");
    const sp = spaces.find((s) => (s.recentTabTitles || []).some((t) => t.toLowerCase().includes(want))) || spaces[0];
    if (!sp) throw new Error("the user has no open Ego tabs");
    if (task) {  // hand Jarvis's own group back first, so nothing stays under its control
      const keep = (await task.tabs()).filter((t) => t.label && !isBlank(t)).map((t) => t.label);
      await task.finish({ keep });
    }
    task = await claimTaskSpace(sp.name || sp.id);
    const tabs = await task.tabs();
    const hit = tabs.find((t) => t.label && (t.title || "").toLowerCase().includes(want));
    if (!hit) throw new Error("no tab matching " + JSON.stringify(title) + "; open: " + tabs.map((t) => t.title || "").join("; ").slice(0, 200));
    cur = hit.label;
    return "now working in your tab " + JSON.stringify(hit.title);
  },
  async finish({ keep }) { await task.finish({ keep: keep || [] }); task = null; return "finished"; },
  async release() {
    // end of a request: hand every page to the user as it is (nothing closes)
    const keep = (await task.tabs()).filter((t) => t.label && !isBlank(t)).map((t) => t.label);
    await task.finish({ keep }); task = null; return "released";
  },
};

async function handle(line) {
  const { id, op, args } = JSON.parse(line);
  try {
    if (!task && (op === "finish" || op === "release")) return { id, ok: true, result: "nothing held" };
    if (!task) await open();
    if (!ops[op]) throw new Error("unknown op " + op);
    let result;
    try { result = await ops[op](args || {}); }
    catch (e) {
      // the user took the space over, or it was closed: reopen once and retry
      if (op !== "finish" && /user_control|agentDelegatedToUser|task ?space/i.test(String(e && e.message))) {
        await open(); result = await ops[op](args || {});
      } else throw e;
    }
    return { id, ok: true, result };
  } catch (e) {
    return { id, ok: false, error: String((e && e.message) || e).slice(0, 400) };
  }
}

await new Promise((resolve) => {
  const srv = net.createServer((sock) => {
    let buf = "";
    let chain = Promise.resolve();  // one command at a time, in order
    sock.setEncoding("utf8");
    sock.on("data", (d) => {
      buf += d;
      let i;
      while ((i = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, i).trim();
        buf = buf.slice(i + 1);
        if (!line) continue;
        chain = chain.then(async () => sock.write(JSON.stringify(await handle(line)) + "\n"));
      }
    });
    sock.on("close", () => { srv.close(); resolve(); });  // Jarvis went away: end the round
    sock.on("error", () => {});
  });
  srv.listen(0, "127.0.0.1", () => fs.writeFileSync(portFile, String(srv.address().port)));
});
