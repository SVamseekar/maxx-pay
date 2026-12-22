import assert from "node:assert/strict";
import test from "node:test";
import { fittedSize, MAX_PIXELS, SEND_AS_IS_BYTES, shrinkScreenshot } from "../app/lib/shrink-image.ts";

test("a phone screenshot keeps its size and a large photo is fitted in proportion", () => {
  assert.deepEqual(fittedSize(1290, 2796), { width: 1290, height: 2796 });
  const photo = fittedSize(3000, 4000);
  assert.ok(photo.width * photo.height <= MAX_PIXELS);
  assert.ok(Math.abs(photo.width / photo.height - .75) < .001);
});

test("small files are sent untouched, so samples are still recognised", async () => {
  const file = new File([new Uint8Array(10)], "a.png", { type: "image/png" });
  assert.equal(await shrinkScreenshot(file), file);
});

test("a large file the browser cannot redraw is sent as it is", async () => {
  const file = new File([new Uint8Array(SEND_AS_IS_BYTES + 1)], "a.png", { type: "image/png" });
  assert.equal(await shrinkScreenshot(file), file);
});
