import { NextResponse, type NextRequest } from "next/server";
import { GateError } from "@/lib/errors";

/**
 * Next.js answers a malformed escape such as `/approvals/%` with a bare 500 before any route
 * runs, so those paths become a normal 404 here. Everything else passes through.
 */
export function proxy(request: NextRequest) {
  const { pathname } = request.nextUrl;
  try {
    decodeURIComponent(pathname);
    return NextResponse.next();
  } catch {
    if (pathname.startsWith("/api/")) {
      const error = new GateError("not_found", 404, "There is no such approval request.");
      return NextResponse.json(error.toBody(), { status: 404 });
    }
    // Not a rewrite: behind a TLS-terminating proxy the URL is https, and Next.js would then
    // try TLS against its own plain HTTP port and answer 500.
    return new NextResponse("Not found: there is no such page.\n", {
      status: 404,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  }
}

export const config = { matcher: ["/approvals/:path*", "/api/approvals/:path*"] };
