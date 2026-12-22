/** Liveness of this app only, so a gate outage does not restart the UI. */
export function GET() {
  return Response.json({ status: "ok" });
}
