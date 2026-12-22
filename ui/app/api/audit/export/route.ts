import type { NextRequest } from "next/server";
import { EXPORT_TIMEOUT_MS } from "@/lib/gate";
import { proxyGet } from "@/lib/proxy";

export function GET(request: NextRequest) {
  return proxyGet(request, "/audit/export", ["format"], EXPORT_TIMEOUT_MS);
}
