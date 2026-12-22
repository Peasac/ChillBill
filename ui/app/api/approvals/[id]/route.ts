import type { NextRequest } from "next/server";
import { proxyApproval } from "@/lib/proxy";

export async function GET(request: NextRequest, { params }: { params: Promise<{ id: string }> }) {
  return proxyApproval(request, (await params).id);
}
