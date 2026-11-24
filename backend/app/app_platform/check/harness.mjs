// Headless UI check for a cockpit-app.v1 package (run by app_platform/check/__init__.py).
//
// Reads one JSON job from stdin and writes one JSON report to stdout. The app's
// UI is served exactly as the real host serves it (same CSP sandbox, same SDK
// path) and framed by a stand-in Cockpit page whose bridge keeps the data in
// memory. Each test starts from an empty store plus its own seed records.
//
// job: { playwrightDir, packageUi, entry, sdkFile, csp, screenshotsDir, slug, title, version, tests: [...] }
import { createRequire } from "node:module";
import { readFile } from "node:fs/promises";
import path from "node:path";

// The first line is the job. A live job (check/live.py) keeps its data in the caller instead of in the page: its
// platform calls go out as {id, call, params} lines and their answers come back as lines.
const waiting = new Map();
let nextCall = 1;
let resolveJob;
const jobLine = new Promise((resolve) => { resolveJob = resolve; });
let pendingInput = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  pendingInput += chunk;
  for (let end = pendingInput.indexOf("\n"); end >= 0; end = pendingInput.indexOf("\n")) {
    const line = pendingInput.slice(0, end);
    pendingInput = pendingInput.slice(end + 1);
    if (!line.trim()) continue;
    const message = JSON.parse(line);
    if (!("id" in message)) resolveJob(message);
    else { waiting.get(message.id)?.(message); waiting.delete(message.id); }
  }
});
process.stdin.on("end", () => process.exit(0));
const job = await jobLine;
const askCaller = (call, params) => new Promise((resolve) => {
  const id = nextCall++;
  waiting.set(id, resolve);
  process.stdout.write(JSON.stringify({ id, call, params }) + "\n");
});
const { chromium } = createRequire(path.join(job.playwrightDir, "package.json"))("playwright");

const ORIGIN = "http://cockpit.test";
const STEP_TIMEOUT = job.live ? 30000 : 5000;
// UI tests run on a fixed date (timers still run), so tests never depend on the day they run.
const FIXED_NOW = "2026-01-05T09:00:00+01:00";
const TYPES = { ".html": "text/html", ".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
  ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".ico": "image/x-icon",
  ".woff": "font/woff", ".woff2": "font/woff2", ".txt": "text/plain" };

// Data placed inside the host page's inline script travels as base64, so a record
// containing "</script>" cannot end the script.
const scriptJson = (value) => `JSON.parse(new TextDecoder().decode(Uint8Array.from(atob("${
  Buffer.from(JSON.stringify(value), "utf8").toString("base64")}"), (c) => c.charCodeAt(0))))`;

function hostPage(test) {
  return `<!doctype html><html><body style="margin:0">
<iframe id="app" src="/app/${job.entry}" sandbox="allow-scripts allow-forms allow-popups allow-modals"
  style="border:0;width:100vw;height:100vh"></iframe>
<script>
  const store = new Map();
  // Each write is a moment later than the one before, so "newest first" is exact.
  let moment = 0;
  const stamp = () => { moment = Math.max(Date.now(), moment + 1); return new Date(moment).toISOString(); };
  for (const [collection, records] of Object.entries(${scriptJson(test.records || {})})) {
    for (const record of records) store.set(collection + "/" + record.key,
      { key: record.key, value: record.value, revision: 1, updated_at: stamp() });
  }
  // The file store: name -> Blob. Seeds arrive as base64.
  const files = new Map();
  for (const [name, seed] of Object.entries(${scriptJson(test.files || {})})) {
    files.set(name, new Blob([Uint8Array.from(atob(seed.base64), (c) => c.charCodeAt(0))], { type: seed.content_type }));
  }
  const functionResults = ${scriptJson(test.functions || {})};
  // What the owner does in Cockpit's camera or picker: each call takes the next answer (plan 20).
  const deviceAnswers = ${scriptJson(test.device || {})};
  const deviceGrants = ${scriptJson(job.deviceGrants || [])};
  const deviceCalls = [];
  window.__deviceCalls = () => deviceCalls.slice();
  const toBlob = (seed) => new Blob([Uint8Array.from(atob(seed.base64), (c) => c.charCodeAt(0))], { type: seed.content_type });
  const httpFunctions = ${scriptJson(job.httpFunctions || [])};
  const readOnly = ${scriptJson(job.readOnly || [])};
  // {workflow id: needs the phone's screen}; starts are recorded, never run.
  const workflows = ${scriptJson(job.workflows || {})};
  const started = [];
  window.__workflows = () => started.slice();
  window.__ready = false;
  window.__appErrors = [];
  window.__records = () => Array.from(store.entries()).map(([id, record]) =>
    ({ collection: id.slice(0, id.indexOf("/")), ...record }));
  window.__files = () => Array.from(files.keys());
  const live = ${job.live ? "true" : "false"};
  async function liveCall(method, params) {
    const sent = { ...params };
    if (sent.data instanceof Blob) {
      const bytes = new Uint8Array(await sent.data.arrayBuffer());
      let text = "";
      for (let i = 0; i < bytes.length; i += 32768) text += String.fromCharCode(...bytes.subarray(i, i + 32768));
      sent.data_base64 = btoa(text);
      sent.contentType = sent.contentType || sent.data.type || null;
      delete sent.data;
    }
    const answer = await window.__live(method, sent);
    if (!answer.ok) fail(answer.status || 0, answer.error);
    return method === "files.get" && answer.result
      ? toBlob({ base64: answer.result.data_base64, content_type: answer.result.content_type }) : answer.result;
  }
  if (live) {
    window.__records = () => liveCall("__records", {});
    window.__files = () => liveCall("__files", {});
    window.__workflows = () => liveCall("__workflows", {});
  }
  const frame = document.getElementById("app");
  function fail(status, error) { const e = new Error(error); e.status = status; throw e; }
  const fileMeta = (name, blob) => ({ name, size: blob.size, content_type: blob.type || "application/octet-stream",
    updated_at: new Date().toISOString() });
  function handle(method, params) {
    if (method.startsWith("device.")) {
      const call = method.slice("device.".length);
      const grant = call === "pickFiles" ? "files" : "camera";
      if (!deviceGrants.includes(grant)) fail(403, 'The manifest has no "' + grant + '" in grants.device');
      const queue = deviceAnswers[call] || [];
      if (!queue.length) fail(422, 'This UI test has no answer for device.' + call + '; add one under "device"');
      deviceCalls.push({ method: call, params });
      const answer = queue.shift();
      if (answer === null) return null;
      if (call === "takePhoto") return toBlob(answer);
      if (call === "pickFiles") return answer.map((item) => new File([toBlob(item)], item.name, { type: item.content_type }));
      return answer;
    }
    if (live) return liveCall(method, params);
    if (method === "files.list")
      return Array.from(files.entries()).filter(([name]) => name.startsWith(params.prefix || ""))
        .sort(([a], [b]) => (a < b ? -1 : 1)).map(([name, blob]) => fileMeta(name, blob));
    if (method === "files.put") {
      if (!(params.data instanceof Blob)) fail(400, "files.put needs a Blob, File or string");
      const blob = params.contentType ? new Blob([params.data], { type: params.contentType }) : params.data;
      files.set(String(params.name), blob);
      return fileMeta(String(params.name), blob);
    }
    if (method === "files.get") return files.get(String(params.name)) || null;
    if (method === "files.delete") return files.delete(String(params.name));
    if (method === "workflows.start") {
      if (!(params.workflow in workflows)) fail(404, "The app has no workflow " + params.workflow);
      if (workflows[params.workflow]) fail(422, "Workflow " + params.workflow + " needs the phone's screen; only Jarvis can start it");
      if (!String(params.goal || "").trim()) fail(422, "A workflow needs a goal");
      started.push({ workflow: params.workflow, goal: String(params.goal) });
      return { task_id: "test-task-" + started.length, status: "queued", url: "/tasks/test-task-" + started.length };
    }
    if (method === "functions.call") {
      if (!httpFunctions.includes(params.name)) fail(403, "Function " + params.name + " has no http trigger");
      const result = functionResults[params.name];
      if (!result) fail(500, "The UI test gives no result for function " + params.name);
      if (result.error) fail(500, result.error);
      return structuredClone(result.output ?? null);
    }
    const id = params.collection + "/" + params.key;
    const current = store.get(id);
    const expected = params.expectedRevision;
    if ((method === "data.put" || method === "data.delete") && (readOnly.includes(params.collection)
        || String(params.collection).startsWith("system."))) fail(403, params.collection + " is read-only for this app; it needs grants.write");
    if (method === "data.get") {
      if (typeof params.unlessRevision === "number" && params.unlessRevision === (current ? current.revision : 0))
        return { key: params.key, revision: params.unlessRevision, unchanged: true };
      return current ? structuredClone(current) : null;
    }
    if (method === "data.put") {
      if (expected !== undefined && expected !== null && expected !== (current ? current.revision : 0))
        fail(409, "Expected revision " + expected + ", found " + (current ? current.revision : 0));
      const record = { key: params.key, value: structuredClone(params.value),
        revision: (current ? current.revision : 0) + 1, updated_at: stamp() };
      store.set(id, record);
      return structuredClone(record);
    }
    if (method === "data.delete") {
      if (!current) return false;
      if (expected !== undefined && expected !== null && expected !== current.revision)
        fail(409, "Expected revision " + expected + ", found " + current.revision);
      store.delete(id);
      return true;
    }
    if (method === "data.query" || method === "data.page") {
      let records = window.__records().filter((record) => record.collection === params.collection)
        .map(({ collection, ...record }) => record);
      const inRange = (value, range) => Object.entries(range).every(([operator, bound]) => {
        if (!["gt", "gte", "lt", "lte"].includes(operator)) fail(422, "A range uses gt, gte, lt, lte");
        if (typeof value !== typeof bound) return false;
        return operator === "gt" ? value > bound : operator === "gte" ? value >= bound
          : operator === "lt" ? value < bound : value <= bound;
      });
      for (const [field, value] of Object.entries(params.where || {}))
        records = records.filter((record) => value !== null && typeof value === "object"
          ? inRange(record.value[field], value) : (record.value[field] ?? null) === value);
      const order = params.order || "-updated_at";
      const field = order.replace(/^-/, "");
      const pick = (record) => field === "updated_at" ? record.updated_at : field === "key" ? record.key : record.value[field];
      // As the real store: missing values first, then numbers, then text; the key breaks ties.
      const rank = (value) => value === null || value === undefined ? [0, 0]
        : typeof value === "number" || typeof value === "boolean" ? [1, Number(value)]
          : [2, typeof value === "string" ? value : JSON.stringify(value)];
      const compare = (a, b) => { const x = [...rank(a[0]), a[1]], y = [...rank(b[0]), b[1]];
        for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] < y[i] ? -1 : 1; return 0; };
      const place = (record) => [pick(record) ?? null, record.key];
      const sign = order.startsWith("-") ? -1 : 1;
      records.sort((a, b) => sign * compare(place(a), place(b)));
      const size = Math.min(params.limit || 50, 200);
      if (method === "data.query") return structuredClone(records.slice(0, size));
      if (params.cursor) {
        const last = JSON.parse(params.cursor);
        if (last[0] !== order) fail(422, "The cursor belongs to a query with another order");
        records = records.filter((record) => sign * compare(place(record), last.slice(1)) > 0);
      }
      const page = records.slice(0, size);
      return structuredClone({ records: page,
        cursor: records.length > size ? JSON.stringify([order, ...place(page[size - 1])]) : null });
    }
    fail(400, "Unknown method " + method);
  }
  window.addEventListener("message", (event) => {
    if (event.source !== frame.contentWindow || !event.data || typeof event.data !== "object") return;
    const message = event.data;
    const reply = (data) => frame.contentWindow.postMessage(data, "*");
    if (message.cockpit === "ready") {
      window.__ready = true;
      reply({ cockpit: "hello", slug: ${scriptJson(job.slug)}, title: ${scriptJson(job.title)}, version: ${job.version},
        target: ${scriptJson(test.open || null)} });
    } else if (message.cockpit === "error") {
      window.__appErrors.push(String(message.message || "") + (message.detail ? "\\n" + message.detail : ""));
    } else if (message.cockpit === "request") {
      Promise.resolve().then(() => handle(message.method, message.params || {})).then(
        (result) => reply({ cockpit: "response", id: message.id, ok: true, result }),
        (error) => reply({ cockpit: "response", id: message.id, ok: false, status: error.status || 0, error: error.message }));
    }
  });
</script></body></html>`;
}

async function serveFile(route, file, headers = {}) {
  try {
    const body = await readFile(file);
    await route.fulfill({ status: 200, body, headers: { "Content-Type": TYPES[path.extname(file).toLowerCase()] || "application/octet-stream", ...headers } });
  } catch {
    await route.fulfill({ status: 404, body: "Not found" });
  }
}

async function poll(check, description) {
  const deadline = Date.now() + STEP_TIMEOUT;
  let last;
  while (Date.now() < deadline) {
    last = await check();
    if (last === true) return;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`${description}${typeof last === "string" ? ` (${last})` : ""}`);
}

async function runStep(page, frame, step) {
  const options = { timeout: STEP_TIMEOUT };
  if ("fill" in step) return frame.locator(step.fill).first().fill(String(step.value ?? ""), options);
  if ("click" in step) return frame.locator(step.click).first().click(options);
  if ("press" in step) return frame.locator(step.press).first().press(step.key, options);
  if ("select" in step) return frame.locator(step.select).first().selectOption(String(step.value), options);
  if ("check" in step) return frame.locator(step.check).first().setChecked(step.value !== false, options);
  if ("wait" in step) return new Promise((resolve) => setTimeout(resolve, Math.min(Number(step.wait) || 0, 2000)));
  if ("upload" in step) {
    const buffer = step.base64 !== undefined ? Buffer.from(step.base64, "base64") : Buffer.from(step.text ?? "", "utf8");
    return frame.locator(step.upload).first().setInputFiles(
      { name: step.name, mimeType: step.content_type || "text/plain", buffer }, options);
  }
  if ("expect_workflows" in step) {
    const { count, workflow = null } = step.expect_workflows;
    return poll(async () => {
      const found = (await page.evaluate(() => window.__workflows())).filter((start) => workflow === null || start.workflow === workflow);
      return found.length === count || `found ${found.length}`;
    }, `Expected ${count} starts of ${workflow || "any workflow"}`);
  }
  if ("expect_files" in step) {
    const { count, prefix = "" } = step.expect_files;
    return poll(async () => {
      const found = (await page.evaluate(() => window.__files())).filter((name) => name.startsWith(prefix));
      return found.length === count || `found ${found.length}: ${JSON.stringify(found.slice(0, 10))}`;
    }, `Expected ${count} files starting with ${JSON.stringify(prefix)}`);
  }
  const inside = step.within ? frame.frameLocator(step.within) : frame;
  if ("expect_text" in step) {
    const scope = inside.locator(step.selector || "body").first();
    return poll(async () => {
      const text = await scope.innerText({ timeout: 500 }).catch(() => "");
      return text.includes(step.expect_text) || `found: ${JSON.stringify(text.slice(0, 300))}`;
    }, `Expected text ${JSON.stringify(step.expect_text)} in ${step.selector || "body"}`);
  }
  if ("expect_count" in step) {
    return poll(async () => {
      const count = await inside.locator(step.expect_count).count();
      return count === step.count || `found ${count}`;
    }, `Expected ${step.count} elements matching ${step.expect_count}`);
  }
  if ("expect_records" in step) {
    const { collection, count, where = {} } = step.expect_records;
    return poll(async () => {
      const records = (await page.evaluate(() => window.__records())).filter((record) => record.collection === collection
        && Object.entries(where).every(([field, value]) => (record.value[field] ?? null) === value));
      return records.length === count || `found ${records.length}`;
    }, `Expected ${count} ${collection} records matching ${JSON.stringify(where)}`);
  }
  throw new Error(`Unknown step ${JSON.stringify(step)}`);
}

async function runTest(browser, test, index) {
  const context = await browser.newContext({ viewport: { width: 420, height: 800 }, timezoneId: "Europe/Amsterdam" });
  if (!job.live) await context.clock.setFixedTime(new Date(FIXED_NOW));
  const page = await context.newPage();
  if (job.live) await page.exposeFunction("__live", (method, params) => askCaller(method, params));
  const problems = [];
  page.on("console", (message) => { if (message.type() === "error") problems.push(`console: ${message.text()}`); });
  page.on("pageerror", (error) => problems.push(`uncaught: ${error.message}`));
  // Tests act as a user who confirms: confirm() and alert() dialogs are accepted.
  page.on("dialog", (dialog) => dialog.accept().catch(() => undefined));
  await context.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== ORIGIN) {
      const granted = (host) => host.startsWith("*.") ? url.hostname.endsWith(host.slice(1)) || url.hostname === host.slice(2)
        : url.hostname === host;
      if (job.live && url.protocol === "https:" && route.request().resourceType() === "image"
          && job.networkHosts.some(granted)) return route.continue();
      problems.push(`blocked request to ${url.origin}: apps cannot use the network`);
      return route.abort();
    }
    if (url.pathname === "/host.html") return route.fulfill({ status: 200, contentType: "text/html", body: hostPage(test) });
    if (url.pathname === "/api/app-host/_sdk/cockpit-app.js") return serveFile(route, job.sdkFile);
    if (url.pathname.startsWith("/app/")) {
      const relative = decodeURIComponent(url.pathname.slice("/app/".length)) || "index.html";
      const file = path.resolve(job.packageUi, relative);
      if (!file.startsWith(path.resolve(job.packageUi) + path.sep)) return route.fulfill({ status: 404, body: "Not found" });
      return serveFile(route, file, { "Content-Security-Policy": job.csp });
    }
    problems.push(`request for a file the package does not serve: ${url.pathname}`);
    return route.fulfill({ status: 404, body: "Not found" });
  });
  const result = { name: test.name, ok: false, error: null, problems, text: "", records: [], screenshot: null };
  try {
    await page.goto(`${ORIGIN}/host.html`);
    await poll(() => page.evaluate(() => window.__ready), "The app never loaded the SDK (cockpit-app.js) and announced itself");
    const frame = page.frameLocator("#app");
    await page.waitForTimeout(300);
    for (const [stepIndex, step] of (test.steps || []).entries()) {
      try { await runStep(page, frame, step); }
      catch (error) { throw new Error(`step ${stepIndex + 1} ${JSON.stringify(step)}: ${error.message.split("\n")[0]}`); }
    }
    await page.waitForTimeout(300);
    result.ok = true;
  } catch (error) {
    result.error = error.message.split("\n").slice(0, 3).join(" ");
  }
  try {
    result.text = (await page.frameLocator("#app").locator("body").innerText({ timeout: 1000 })).slice(0, 2000);
    if (!job.live) result.records = await page.evaluate(() => window.__records());
    problems.push(...(await page.evaluate(() => window.__appErrors)).map((error) => `reported: ${error}`));
    if (job.screenshotsDir) {
      result.screenshot = path.join(job.screenshotsDir, `${String(index).padStart(2, "0")}.png`);
      await page.screenshot({ path: result.screenshot });
    }
  } catch { /* the failure above already explains it */ }
  result.ok = result.ok && problems.length === 0;
  await context.close();
  return result;
}

const browser = await chromium.launch();
const results = [];
try {
  for (const [index, test] of (job.live ? job.tests : [{ name: "loads", steps: [] }, ...job.tests]).entries()) {
    results.push(await runTest(browser, test, index));
  }
} finally {
  await browser.close();
}
process.stdout.write(JSON.stringify({ tests: results }) + "\n", () => process.exit(0));
