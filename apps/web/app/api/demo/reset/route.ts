import { NextResponse } from "next/server";
import { apiFetch, forwardHeaders, relayJson } from "../../../lib/upstream";
export async function POST(request: Request) {
  try {
    const response = await apiFetch(`/demo/reset`, { method: "POST", headers: forwardHeaders(request), signal: AbortSignal.timeout(15000) });
    return await relayJson(response);
  } catch { return NextResponse.json({ message: "Reset failed. Check the API and retry." }, { status: 503 }); }
}
