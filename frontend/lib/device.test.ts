import { describe, expect, it } from "vitest";

import { BARCODE_FORMATS, DEFAULT_MAX_SIDE, deviceAllowed, deviceRequest, fitWithin, typedCode } from "./device";

describe("device requests", () => {
  it("needs the matching grant", () => {
    expect(deviceAllowed("device.scanBarcode", ["camera"])).toBe(true);
    expect(deviceAllowed("device.takePhoto", ["files"])).toBe(false);
    expect(deviceAllowed("device.pickFiles", ["files"])).toBe(true);
    expect(deviceAllowed("device.pickFiles", undefined)).toBe(false);
  });

  it("fills in defaults and drops what it doesn't know", () => {
    expect(deviceRequest("device.scanBarcode", {})).toEqual({ kind: "scan", formats: BARCODE_FORMATS });
    expect(deviceRequest("device.scanBarcode", { formats: ["nope"] })).toEqual({ kind: "scan", formats: BARCODE_FORMATS });
    expect(deviceRequest("device.takePhoto", { facing: "user", maxSide: 99999 }))
      .toEqual({ kind: "photo", facing: "user", maxSide: 4096 });
    expect(deviceRequest("device.takePhoto", { maxSide: "x" })).toEqual({ kind: "photo", facing: "environment", maxSide: DEFAULT_MAX_SIDE });
    expect(deviceRequest("device.pickFiles", { multiple: true })).toEqual({ kind: "pick", accept: "image/*", multiple: true });
  });

  it("shrinks photos to the longest side and keeps small ones", () => {
    expect(fitWithin(4000, 3000, 1600)).toEqual({ width: 1600, height: 1200 });
    expect(fitWithin(800, 600, 1600)).toEqual({ width: 800, height: 600 });
  });

  it("accepts a typed code", () => {
    expect(typedCode("  8710400000000 ")).toEqual({ code: "8710400000000", format: "typed" });
    expect(typedCode("   ")).toBeNull();
  });
});
