// GPT-Live side of the Gemini Live pilot: the same spoken requests, Jarvis's real GPT-Live session config (client
// delegation) and the same fake router receipts, so the two voice models can be compared. Nothing is started.
//
// A headless Chromium page (Playwright from frontend/node_modules) holds the WebRTC call, as the browser client does:
// it plays the cached request audio into the call and times the first audible reply audio. This script creates the
// session over HTTP and attaches the sideband, where delegations get their fake receipt as commentary.
//
// usage (from backend/):
//   uv run --no-sync python ../scripts/gemini-live-pilot.py --export-gpt ../.cockpit/gemini-live-pilot/gpt-cases.json
//   node ../scripts/gpt-live-pilot.mjs ../.cockpit/gemini-live-pilot/gpt-cases.json [--cases a,b] [--out NAME]
// Output: .cockpit/gemini-live-pilot/gpt-<NAME>/ (results.json, <case>.webm).
import { createRequire } from "node:module";
import { readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { randomUUID } from "node:crypto";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(join(ROOT, "frontend", "package.json"));
const { chromium } = require("playwright");
const WebSocket = require("ws");

const argv = process.argv.slice(2);
const opt = (name, fallback) => (argv.includes(name) ? argv[argv.indexOf(name) + 1] : fallback);
const spec = JSON.parse(readFileSync(argv[0], "utf-8"));
const wanted = new Set((opt("--cases", "") || "").split(",").filter(Boolean));
const cases = spec.cases.filter((c) => !wanted.size || wanted.has(c.id));
const stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 15);
const outDir = join(ROOT, ".cockpit", "gemini-live-pilot", "gpt-" + opt("--out", stamp));
mkdirSync(outDir, { recursive: true });

const envLine = readFileSync(join(ROOT, ".env"), "utf-8").split(/\r?\n/).find((l) => l.startsWith("OPENAI_API_KEY="));
if (!envLine) throw new Error("OPENAI_API_KEY is not in .env");
const apiKey = envLine.slice("OPENAI_API_KEY=".length).trim().replace(/^["']|["']$/g, "");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Runs in the page: one WebRTC call whose microphone is the request audio.
const PAGE = `
window.pilot = { events: [], loud: [], chunks: [] };
window.pilotSetup = async (wavB64) => {
  const ctx = new AudioContext({ sampleRate: 48000 });
  const bytes = Uint8Array.from(atob(wavB64), (c) => c.charCodeAt(0));
  const buffer = await ctx.decodeAudioData(bytes.buffer);
  const mic = ctx.createMediaStreamDestination();
  const pc = new RTCPeerConnection();
  pc.addTrack(mic.stream.getAudioTracks()[0], mic.stream);
  const dc = pc.createDataChannel("oai-events");
  dc.onmessage = (e) => {
    const m = JSON.parse(e.data);
    pilot.events.push([performance.now(), m.type]);
    if (m.type === "session.started") pilot.started = performance.now();
  };
  pc.ontrack = (ev) => {
    const stream = ev.streams[0] || new MediaStream([ev.track]);
    const el = new Audio(); el.srcObject = stream; el.muted = true; el.play().catch(() => {});
    const an = ctx.createAnalyser(); an.fftSize = 1024;
    ctx.createMediaStreamSource(stream).connect(an);
    const data = new Float32Array(1024);
    const rec = new MediaRecorder(stream); rec.ondataavailable = (e) => pilot.chunks.push(e.data); rec.start(250);
    pilot.recorder = rec;
    setInterval(() => {
      an.getFloatTimeDomainData(data);
      let peak = 0; for (const v of data) peak = Math.max(peak, Math.abs(v));
      const t = performance.now();
      if (peak > 0.025) {  // the same level the Gemini side counts as audible (800 of 32768)
        if (!pilot.loud.length || t - pilot.loud[pilot.loud.length - 1] > 40) pilot.loud.push(t);
        if (pilot.speechEnd && !pilot.firstAudible && t > pilot.speechEnd) pilot.firstAudible = t;
      }
    }, 10);
  };
  await pc.setLocalDescription(await pc.createOffer());
  await new Promise((done) => {
    if (pc.iceGatheringState === "complete") return done();
    pc.onicegatheringstatechange = () => pc.iceGatheringState === "complete" && done();
    setTimeout(done, 3000);
  });
  Object.assign(pilot, { pc, ctx, buffer, mic });
  return pc.localDescription.sdp;
};
window.pilotAnswer = (sdp) => pilot.pc.setRemoteDescription({ type: "answer", sdp });
window.pilotSpeak = () => {
  const s = pilot.ctx.createBufferSource(); s.buffer = pilot.buffer; s.connect(pilot.mic);
  s.onended = () => { pilot.speechEnd = performance.now(); };
  s.start();
};
window.pilotRecording = async () => {
  if (!pilot.recorder) return "";
  await new Promise((r) => { pilot.recorder.onstop = r; pilot.recorder.stop(); });
  const blob = new Blob(pilot.chunks, { type: "audio/webm" });
  const buf = new Uint8Array(await blob.arrayBuffer());
  let s = ""; for (let i = 0; i < buf.length; i += 0x8000) s += String.fromCharCode(...buf.subarray(i, i + 0x8000));
  return btoa(s);
};
`;

async function runCase(browser, c) {
  const result = { id: c.id, expect: c.expect, calls: [], heard: "", said: "", event_types: {} };
  const page = await browser.newPage();
  let ws;
  try {
    await page.setContent("<html><body>pilot</body></html>");
    await page.addScriptTag({ content: PAGE });
    const offer = await page.evaluate((b64) => window.pilotSetup(b64), readFileSync(c.wav).toString("base64"));
    const created = await fetch(`${spec.base_url.replace(/\/$/, "")}/live/sessions`, {
      method: "POST",
      headers: { Authorization: `Bearer ${apiKey}`, "Content-Type": "application/json" },
      body: JSON.stringify({ session: spec.session, transport: { type: "webrtc", sdp: offer } }),
    });
    if (created.status !== 201) throw new Error(`session creation HTTP ${created.status}: ${(await created.text()).slice(0, 300)}`);
    const body = await created.json();
    await page.evaluate((sdp) => window.pilotAnswer(sdp), body.transport.sdp);
    ws = new WebSocket(`wss://api.openai.com/v1/live/sessions/${encodeURIComponent(body.session.id)}/attach`,
      { headers: { Authorization: `Bearer ${apiKey}` } });
    let started = false;
    ws.on("message", async (raw) => {
      const m = JSON.parse(raw.toString());
      result.event_types[m.type] = (result.event_types[m.type] || 0) + 1;
      if (m.type === "session.started") started = true;
      if (m.type === "session.input_transcript.delta") result.heard += m.delta || "";
      if (m.type === "session.output_transcript.delta") result.said += m.delta || "";
      if (m.usage) result.usage = m.usage;
      if (m.response?.usage) result.usage = m.response.usage;
      if (m.type === "session.delegation.created" && m.delegation?.id) {
        const t = await page.evaluate(() => performance.now());
        const speechEnd = await page.evaluate(() => window.pilot.speechEnd);
        result.calls.push({ name: "delegate", after_speech_ms: speechEnd ? Math.round(t - speechEnd) : null, at: t });
        ws.send(JSON.stringify({ type: "session.commentary.append", event_id: `pilot-result:${randomUUID()}`,
          delegation_id: m.delegation.id, content: c.receipt || "Done." }));
      }
      if (m.type === "error") result.provider_error = JSON.stringify(m).slice(0, 300);
    });
    await new Promise((ok, fail) => { ws.once("open", ok); ws.once("error", fail); });
    for (let i = 0; i < 150 && !started && !(await page.evaluate(() => window.pilot.started)); i++) await sleep(100);
    await sleep(300);
    await page.evaluate(() => window.pilotSpeak());
    let speechEnd;
    while (!(speechEnd = await page.evaluate(() => window.pilot.speechEnd))) await sleep(50);
    // Listen until the reply is over: 2.5 s quiet after audible audio (after the receipt when it delegated),
    // 10 s quiet after a delegation that is never spoken, or 25 s in all.
    for (;;) {
      await sleep(200);
      const s = await page.evaluate(() => ({ now: performance.now(), loud: window.pilot.loud }));
      const call = result.calls[result.calls.length - 1];
      const after = (t0) => s.loud.filter((t) => t > t0);
      const lastLoud = s.loud[s.loud.length - 1] || 0;
      if (s.now - speechEnd > 25000) { result.timeout = true; break; }
      if (call) {
        if (after(call.at).length && s.now - lastLoud > 2500) break;
        if (!after(call.at).length && s.now - call.at > 10000) break;
      } else if (after(speechEnd).length && s.now - lastLoud > 2500) break;
    }
    const pilot = await page.evaluate(() => ({ speechEnd: window.pilot.speechEnd, first: window.pilot.firstAudible,
      loud: window.pilot.loud }));
    if (pilot.first) result.first_audio_ms = Math.round(pilot.first - pilot.speechEnd);
    const call = result.calls[result.calls.length - 1];
    if (call) result.spoke_before_receipt = pilot.loud.some((t) => t > pilot.speechEnd && t < call.at);
    result.delegated = result.calls.length > 0;
    const audio = await page.evaluate(() => window.pilotRecording());
    if (audio) writeFileSync(join(outDir, `${c.id}.webm`), Buffer.from(audio, "base64"));
    for (const x of result.calls) delete x.at;
  } catch (error) {
    result.error = String(error).slice(0, 300);
  } finally {
    try { ws?.send(JSON.stringify({ type: "session.close", event_id: `pilot-close:${randomUUID()}` })); } catch {}
    ws?.close();
    await page.close();
  }
  return result;
}

const browser = await chromium.launch({ args: ["--autoplay-policy=no-user-gesture-required"] });
const results = [];
try {
  for (const c of cases) {
    const r = await runCase(browser, c);
    results.push(r);
    const line = r.error ? `ERR ${r.error}` :
      `${String(r.first_audio_ms ?? "-").padStart(5)} ms  ${r.delegated ? "DELEG" : "answr"}  ` +
      `${r.delegated === (c.expect === "delegate") ? "ok  " : "MISS"}  ${JSON.stringify(r.said.slice(0, 110))}`;
    console.log(`${c.id.padEnd(11)} ${line}`);
  }
} finally {
  await browser.close();
}
const timed = results.filter((r) => r.first_audio_ms != null).map((r) => r.first_audio_ms).sort((a, b) => a - b);
const median = timed.length ? (timed.length % 2 ? timed[(timed.length - 1) / 2]
  : (timed[timed.length / 2 - 1] + timed[timed.length / 2]) / 2) : null;
const summary = {
  model: spec.session.model, cases: results.length, first_audio_ms_median: median,
  first_audio_ms_max: timed.length ? timed[timed.length - 1] : null,
  delegation_matches: results.filter((r) => !r.error && r.delegated === (r.expect === "delegate")).length,
  errors: results.filter((r) => r.error).length,
};
writeFileSync(join(outDir, "results.json"), JSON.stringify({ summary, results }, null, 2));
console.log(JSON.stringify(summary, null, 2));
console.log("output:", outDir);
