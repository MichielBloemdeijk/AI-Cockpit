/**
 * Device services the Cockpit page gives apps (docs/jarvis-tasks/20-camera-and-photos-for-apps.md).
 *
 * An app asks through the bridge (`cockpit.device.*`); this page owns the camera and the file picker,
 * so the app frame keeps its sandbox and every app scans and photographs the same, tested way.
 */

import type { ReadInputBarcodeFormat } from "zxing-wasm/reader";

export type DeviceMethod = "device.scanBarcode" | "device.takePhoto" | "device.pickFiles";
export type DeviceGrant = "camera" | "files";

export const DEVICE_METHODS: Record<DeviceMethod, DeviceGrant> = {
  "device.scanBarcode": "camera",
  "device.takePhoto": "camera",
  "device.pickFiles": "files",
};

export const isDeviceMethod = (method: string): method is DeviceMethod => method in DEVICE_METHODS;

/** Whether an app with these grants may make this call. */
export function deviceAllowed(method: DeviceMethod, grants: readonly string[] | undefined): boolean {
  return (grants ?? []).includes(DEVICE_METHODS[method]);
}

/** What one device call asks for, checked and with defaults filled in. */
export type DeviceRequest =
  | { kind: "scan"; formats: BarcodeFormat[] }
  | { kind: "photo"; facing: "environment" | "user"; maxSide: number }
  | { kind: "pick"; accept: string; multiple: boolean };

export type BarcodeFormat = "ean_13" | "ean_8" | "upc_a" | "upc_e" | "qr_code" | "code_128";
export const BARCODE_FORMATS: BarcodeFormat[] = ["ean_13", "ean_8", "upc_a", "upc_e", "qr_code", "code_128"];
const ZXING_FORMATS: Record<BarcodeFormat, string> = {
  ean_13: "EAN13", ean_8: "EAN8", upc_a: "UPCA", upc_e: "UPCE", qr_code: "QRCode", code_128: "Code128",
};
const FROM_ZXING: Record<string, BarcodeFormat> = Object.fromEntries(
  Object.entries(ZXING_FORMATS).map(([ours, theirs]) => [theirs, ours as BarcodeFormat]));

export const DEFAULT_MAX_SIDE = 1600;

export function deviceRequest(method: DeviceMethod, params: Record<string, unknown>): DeviceRequest {
  if (method === "device.scanBarcode") {
    const asked = Array.isArray(params.formats) ? params.formats : BARCODE_FORMATS;
    const formats = asked.filter((format): format is BarcodeFormat => BARCODE_FORMATS.includes(format as BarcodeFormat));
    return { kind: "scan", formats: formats.length ? formats : BARCODE_FORMATS };
  }
  if (method === "device.takePhoto") {
    const side = Number(params.maxSide);
    return { kind: "photo", facing: params.facing === "user" ? "user" : "environment",
      maxSide: Number.isFinite(side) && side >= 200 ? Math.min(side, 4096) : DEFAULT_MAX_SIDE };
  }
  return { kind: "pick", accept: typeof params.accept === "string" ? params.accept : "image/*",
    multiple: params.multiple === true };
}

export interface ScanResult {
  code: string;
  format: BarcodeFormat | "typed";
}

interface NativeDetector {
  detect(source: CanvasImageSource): Promise<{ rawValue: string; format: string }[]>;
}

declare global {
  interface Window {
    BarcodeDetector?: {
      new (options: { formats: string[] }): NativeDetector;
      getSupportedFormats(): Promise<string[]>;
    };
  }
}

/** Decodes frames: the browser's own BarcodeDetector where it has the formats, else zxing (WebAssembly). */
export interface FrameDecoder {
  decode(canvas: HTMLCanvasElement): Promise<ScanResult | null>;
}

export async function createDecoder(formats: BarcodeFormat[]): Promise<FrameDecoder> {
  const Native = typeof window !== "undefined" ? window.BarcodeDetector : undefined;
  if (Native) {
    try {
      const supported = new Set(await Native.getSupportedFormats());
      if (formats.every((format) => supported.has(format))) {
        const detector = new Native({ formats });
        return {
          async decode(canvas) {
            const found = (await detector.detect(canvas))[0];
            return found ? { code: found.rawValue, format: found.format as BarcodeFormat } : null;
          },
        };
      }
    } catch {
      // Fall through to zxing.
    }
  }
  const zxing = await import("zxing-wasm/reader");
  zxing.prepareZXingModule({
    overrides: { locateFile: (path: string, prefix: string) => (path.endsWith(".wasm") ? "/zxing/zxing_reader.wasm" : prefix + path) },
  });
  const wanted = formats.map((format) => ZXING_FORMATS[format]) as ReadInputBarcodeFormat[];
  return {
    async decode(canvas) {
      const context = canvas.getContext("2d", { willReadFrequently: true });
      if (!context) return null;
      const image = context.getImageData(0, 0, canvas.width, canvas.height);
      const found = (await zxing.readBarcodes(image, { formats: wanted, tryHarder: true, maxNumberOfSymbols: 1 }))
        .find((result) => result.isValid);
      return found ? { code: found.text, format: FROM_ZXING[found.format] ?? "code_128" } : null;
    },
  };
}

/** The size a frame is scaled to so its longest side is at most `maxSide`. */
export function fitWithin(width: number, height: number, maxSide: number): { width: number; height: number } {
  const scale = Math.min(1, maxSide / Math.max(width, height));
  return { width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale)) };
}

/** A JPEG of the video's current frame, resized to at most `maxSide`. */
export function capturePhoto(video: HTMLVideoElement, maxSide: number): Promise<Blob> {
  const { width, height } = fitWithin(video.videoWidth, video.videoHeight, maxSide);
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  canvas.getContext("2d")?.drawImage(video, 0, 0, width, height);
  return new Promise((resolve, reject) => canvas.toBlob(
    (blob) => (blob ? resolve(blob) : reject(new Error("The photo could not be encoded"))), "image/jpeg", 0.88));
}

/** A code typed by hand when a label won't scan: digits for retail codes, anything for others. */
export function typedCode(value: string): ScanResult | null {
  const code = value.trim();
  return code ? { code, format: "typed" } : null;
}
