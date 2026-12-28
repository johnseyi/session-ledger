// UI capture/check via the Chrome DevTools Protocol (exact CSS-pixel viewports; headless Chrome alone cannot go below 500 px).
// node scripts/ui-capture.mjs shot <url> <out.png> <cssWidth> [deviceScaleFactor=1] [cssHeight=900]
//   Full-page capture at an exact CSS width. Browser zoom Z on a W-px window is emulated as width W/Z with scale Z.
// node scripts/ui-capture.mjs eval <url> <cssWidth> <js>      prints JSON.stringify(result of js) after load
// THEME=light|dark forces prefers-color-scheme (default: the OS setting).
// node scripts/ui-capture.mjs keys <url> <cssWidth> <script.json>   runs [{key|eval|wait|reload|shot}] steps, prints a log
import { spawn } from "node:child_process";
import { mkdtempSync, writeFileSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const port = 9300 + Math.floor(Math.random() * 500);
const profile = mkdtempSync(join(tmpdir(), "sl-cdp-"));
const proc = spawn(CHROME, ["--headless=new", "--disable-gpu", "--hide-scrollbars", `--remote-debugging-port=${port}`,
  `--user-data-dir=${profile}`, "--window-size=1400,1000", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function connect() {
  for (let i = 0; i < 50; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
      const page = list.find((t) => t.type === "page");
      if (page) return page.webSocketDebuggerUrl;
    } catch { /* not up yet */ }
    await sleep(100);
  }
  throw new Error("chrome did not start");
}

const ws = new WebSocket(await connect());
await new Promise((r) => ws.addEventListener("open", r, { once: true }));
let id = 0;
const pending = new Map();
const waiters = [];
ws.addEventListener("message", (m) => {
  const msg = JSON.parse(m.data);
  if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); }
  else if (msg.method) for (const w of [...waiters]) if (w.method === msg.method) { w.resolve(msg); waiters.splice(waiters.indexOf(w), 1); }
});
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const i = ++id; pending.set(i, (msg) => (msg.error ? reject(new Error(method + ": " + msg.error.message)) : resolve(msg.result)));
  ws.send(JSON.stringify({ id: i, method, params }));
});
const once = (method) => new Promise((resolve) => waiters.push({ method, resolve }));
const evaluate = async (expr) => (await send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true })).result.value;

async function open(url, width, dsf = 1, height = 900) {
  await send("Page.enable");
  await send("Runtime.enable");
  await send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: dsf, mobile: false });
  if (process.env.THEME) await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: process.env.THEME }] });
  const loaded = once("Page.loadEventFired");
  await send("Page.navigate", { url });
  await loaded;
  await sleep(1500);                                   // let the app fetch and render
}

async function shot(out, width, dsf) {
  const m = await send("Page.getLayoutMetrics");
  const h = Math.ceil(m.cssContentSize.height);
  const w = Math.ceil(m.cssContentSize.width);
  const r = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true,
    clip: { x: 0, y: 0, width: Math.max(w, width), height: h, scale: 1 } });
  writeFileSync(out, Buffer.from(r.data, "base64"));
  return { out, cssWidth: width, contentWidth: w, contentHeight: h, deviceScaleFactor: dsf };
}

async function key(k) {
  const map = { Tab: [9, "Tab"], Enter: [13, "Enter"], Space: [32, " "], ArrowDown: [40, "ArrowDown"], ArrowUp: [38, "ArrowUp"],
    Escape: [27, "Escape"], End: [35, "End"], Home: [36, "Home"] };
  const shift = k.startsWith("Shift+");
  const name = shift ? k.slice(6) : k;
  const [code, keyName] = map[name];
  const base = { windowsVirtualKeyCode: code, key: keyName, code: name === "Space" ? "Space" : keyName, modifiers: shift ? 8 : 0 };
  await send("Input.dispatchKeyEvent", { type: "keyDown", ...base, text: name === "Enter" ? "\r" : name === "Space" ? " " : undefined });
  await send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  await sleep(120);
}

const FOCUS = `(() => { const e = document.activeElement; if (!e || e === document.body) return "(body)";
  const label = e.getAttribute("aria-label") || e.textContent.trim().replace(/\\s+/g, " ").slice(0, 60);
  const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
  return { tag: e.tagName.toLowerCase(), label, current: e.getAttribute("aria-current") || e.getAttribute("aria-pressed") || null,
           visibleOutline: cs.outlineStyle !== "none" && parseFloat(cs.outlineWidth) >= 2, inViewport: r.bottom > 0 && r.top < innerHeight }; })()`;

try {
  const [cmd, url, ...rest] = process.argv.slice(2);
  if (cmd === "shot") {
    const [out, w, dsf = "1", h = "900"] = rest;
    await open(url, +w, +dsf, +h);
    console.log(JSON.stringify(await shot(out, +w, +dsf)));
  } else if (cmd === "eval") {
    const [w, js] = rest;
    await open(url, +w);
    console.log(JSON.stringify(await evaluate(js)));
  } else if (cmd === "keys") {
    const [w, file] = rest;
    await open(url, +w);
    for (const step of JSON.parse(readFileSync(file, "utf8"))) {
      if (step.key) { for (let i = 0; i < (step.times || 1); i++) await key(step.key); console.log(JSON.stringify({ key: step.key, times: step.times || 1, focus: await evaluate(FOCUS) })); }
      else if (step.eval) console.log(JSON.stringify({ eval: step.label || step.eval.slice(0, 40), value: await evaluate(step.eval) }));
      else if (step.wait) await sleep(step.wait);
      else if (step.reload) { const l = once("Page.loadEventFired"); await send("Page.reload"); await l; await sleep(1500); console.log(JSON.stringify({ reload: true, url: await evaluate("location.href") })); }
      else if (step.shot) console.log(JSON.stringify(await shot(step.shot, +w, 1)));
    }
  }
} finally {
  ws.close(); proc.kill(); await sleep(200); rmSync(profile, { recursive: true, force: true });
}
