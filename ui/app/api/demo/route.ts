import type { NextRequest } from "next/server";
import { clientAddress, resolveAccess } from "@/lib/access";
import { GateError } from "@/lib/errors";
import { publicForm, readField, seeOther } from "@/lib/forms";
import { callGate } from "@/lib/gate";

/** Starts the clerk on an example in the visitor's own sandbox. */
export function POST(request: NextRequest) {
  return publicForm(request, "/demo", async () => {
    const example = await readField(request, "example");
    const access = resolveAccess(request.headers, (name) => request.cookies.get(name)?.value);
    if (access.via !== "sandbox") throw new GateError("login_required", 401, "Start a sandbox first.");
    await callGate("/demo", {
      session: access.session,
      body: { example },
      client: clientAddress(request.headers),
    });
    return seeOther("/demo");
  });
}
