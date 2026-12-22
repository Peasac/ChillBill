import type { NextRequest } from "next/server";
import { clientAddress, resolveAccess, SANDBOX_COOKIE, seal } from "@/lib/access";
import { DEFAULT_SESSION } from "@/lib/contracts";
import { GateError } from "@/lib/errors";
import { cookie, publicForm, readField, seeOther } from "@/lib/forms";
import { callGate } from "@/lib/gate";
import { NewSandbox } from "@/lib/public";

/** Ends the visitor's current sandbox, if there is one, so that its place becomes free. */
async function endCurrent(request: NextRequest): Promise<void> {
  try {
    const access = resolveAccess(request.headers, (name) => request.cookies.get(name)?.value);
    if (access.via === "sandbox") {
      await callGate("/sandbox", { session: access.session, method: "DELETE" });
    }
  } catch (error) {
    // It ends by itself after 30 minutes.
    if (!(error instanceof GateError)) throw error;
  }
}

/** Starts a new sandbox, or leaves the current one. The gate chooses the session ID. */
export function POST(request: NextRequest) {
  return publicForm(request, "/welcome", async (guard) => {
    const action = await readField(request, "action");
    if (!guard.sandbox) throw new GateError("not_found", 404, "There is no sandbox.");
    if (action === "leave") {
      await endCurrent(request);
      return seeOther("/welcome", cookie(request, SANDBOX_COOKIE, "", { maxAge: 0 }));
    }
    if (action !== "start") throw new GateError("invalid", 422, "Unknown action.");
    const reply = await callGate("/sandbox", {
      session: DEFAULT_SESSION,
      method: "POST",
      client: clientAddress(request.headers),
    });
    const created = NewSandbox(await reply.json());
    await endCurrent(request);
    const sealed = seal(guard, "sandbox", created.session_id, created.expires_at);
    const maxAge = Math.max(0, created.expires_at - Math.floor(Date.now() / 1000));
    return seeOther("/demo", cookie(request, SANDBOX_COOKIE, sealed, { maxAge }));
  });
}
