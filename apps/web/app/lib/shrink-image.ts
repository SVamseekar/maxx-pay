/** Screenshots above this are made smaller before upload; prices and titles stay readable. */
export const SEND_AS_IS_BYTES = 1.5 * 1024 * 1024;
export const MAX_PIXELS = 4_500_000;

/** The size to draw at: the same shape, with at most MAX_PIXELS pixels, and never enlarged. */
export function fittedSize(width: number, height: number): { width: number; height: number } {
  const scale = Math.min(1, Math.sqrt(MAX_PIXELS / (width * height)));
  return { width: Math.max(1, Math.floor(width * scale)), height: Math.max(1, Math.floor(height * scale)) };
}

/** The screenshot to upload. Small ones are sent untouched, as is one the browser cannot redraw. */
export async function shrinkScreenshot(file: File): Promise<Blob> {
  if (file.size <= SEND_AS_IS_BYTES) return file;
  try {
    const image = await createImageBitmap(file);
    const size = fittedSize(image.width, image.height);
    const canvas = document.createElement("canvas");
    canvas.width = size.width; canvas.height = size.height;
    const paper = canvas.getContext("2d");
    if (!paper) return file;
    paper.fillStyle = "#fff"; // JPEG has no transparency
    paper.fillRect(0, 0, size.width, size.height);
    paper.drawImage(image, 0, 0, size.width, size.height);
    image.close();
    const smaller = await new Promise<Blob | null>(done => canvas.toBlob(done, "image/jpeg", .88));
    return smaller && smaller.size < file.size ? smaller : file;
  } catch {
    return file;
  }
}
