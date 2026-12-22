import type { NextRequest } from "next/server";
import { proxyDecision } from "@/lib/proxy";

export async function POST(request: NextRequest, { params }: { params: Promise<{ id: string }> }) {
  return proxyDecision(request, (await params).id, "approve");
}
