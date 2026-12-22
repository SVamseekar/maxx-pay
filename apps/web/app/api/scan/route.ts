import { NextResponse } from "next/server";
import { apiFetch, forwardHeaders, relayJson } from "../../lib/upstream";
export const dynamic = "force-dynamic";

export async function POST(request: Request) {
  const megabytes = Number(process.env.SCAN_MAX_UPLOAD_MB ?? 8);
  const max = megabytes * 1024 * 1024;
  if (Number(request.headers.get("content-length")) > max) {
    return NextResponse.json({ message: `Choose an image up to ${megabytes} MB.` }, { status: 413 });
  }
  try {
    const reader = request.body?.getReader();
    if (!reader) return NextResponse.json({ message: "Choose a screenshot." }, { status: 422 });
    const chunks: Uint8Array[] = [];
    let length = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      length += value.byteLength;
      if (length > max) {
        await reader.cancel();
        return NextResponse.json({ message: `Choose an image up to ${megabytes} MB.` }, { status: 413 });
      }
      chunks.push(value);
    }
    const body = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.length; }
    const query = new URL(request.url).search;
    const upstream = await apiFetch(`/scan${query}`, {
      method: "POST", headers: forwardHeaders(request, { "Content-Type": request.headers.get("content-type") ?? "application/octet-stream" }),
      body, signal: AbortSignal.timeout(105000),
    });
    return await relayJson(upstream);
  } catch {
    return NextResponse.json({ message: "Cannot complete the scan. Check that the API is running, then retry." }, { status: 503 });
  }
}
