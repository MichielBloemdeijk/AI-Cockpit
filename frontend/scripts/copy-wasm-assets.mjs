// Copies WebAssembly assets the browser loads from this origin (never a CDN) into public/:
// the voice activity model (public/vad) and the barcode reader for app camera scans (public/zxing, plan 20).
import { copyFileSync, existsSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const vad = join(root, "public", "vad");
const zxing = join(root, "public", "zxing");
mkdirSync(vad, { recursive: true });
mkdirSync(zxing, { recursive: true });

const vadRoot = join(root, "node_modules", "@ricky0123", "vad-web", "dist");
const ortRoot = join(root, "node_modules", "onnxruntime-web", "dist");
const zxingRoot = join(root, "node_modules", "zxing-wasm", "dist", "reader");
const assets = [
  [join(vadRoot, "silero_vad_v5.onnx"), join(vad, "silero_vad_v5.onnx")],
  [join(vadRoot, "vad.worklet.bundle.min.js"), join(vad, "vad.worklet.bundle.min.js")],
  [join(ortRoot, "ort-wasm-simd-threaded.mjs"), join(vad, "ort-wasm-simd-threaded.mjs")],
  [join(ortRoot, "ort-wasm-simd-threaded.wasm"), join(vad, "ort-wasm-simd-threaded.wasm")],
  // The main onnxruntime-web entry uses the JSEP build on browsers with
  // WebGPU support (including current Android Chrome), even when inference
  // ultimately runs on WASM. Both files must be served beside the base build.
  [join(ortRoot, "ort-wasm-simd-threaded.jsep.mjs"), join(vad, "ort-wasm-simd-threaded.jsep.mjs")],
  [join(ortRoot, "ort-wasm-simd-threaded.jsep.wasm"), join(vad, "ort-wasm-simd-threaded.jsep.wasm")],
  [join(zxingRoot, "zxing_reader.wasm"), join(zxing, "zxing_reader.wasm")],
];
for (const [source, destination] of assets) {
  if (!existsSync(source)) throw new Error(`Required WebAssembly asset is missing: ${source}`);
  copyFileSync(source, destination);
}
