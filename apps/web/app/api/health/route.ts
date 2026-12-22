import { NextResponse } from "next/server";
import { apiFetch } from "../../lib/upstream";
export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const upstream = await apiFetch("/health/ready", {
      signal: AbortSignal.timeout(10000),
    });
    const health = await upstream.json();
    if (!upstream.ok || health.status !== "ok" || health.service !== "maxx-api" || health.database !== "ok") {
      return NextResponse.json({ status: "unavailable", message: "API or database is unavailable." }, { status: 503 });
    }
    return NextResponse.json(health);
  } catch {
    return NextResponse.json({ status: "unavailable", message: "Cannot reach the API. Check that it is running." }, { status: 503 });
  }
}
