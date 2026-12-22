import type { NextRequest } from "next/server";
import {
  clientAddress,
  isPassword,
  LOGIN_COOKIE,
  LOGIN_SECONDS,
  newLogin,
  SANDBOX_COOKIE,
} from "@/lib/access";
import { DEFAULT_SESSION } from "@/lib/contracts";
import { cookie, logEvent, publicForm, readField, seeOther } from "@/lib/forms";
import { callGate } from "@/lib/gate";

export function POST(request: NextRequest) {
  return publicForm(request, "/welcome", async (guard) => {
    const entered = await readField(request, "password");
    // The attempt counts before the password is compared, so parallel guesses gain nothing.
    await callGate("/login-attempts", {
      session: DEFAULT_SESSION,
      method: "POST",
      client: clientAddress(request.headers),
    });
    const ok = isPassword(guard, entered);
    logEvent("login", { ok });
    if (!ok) return seeOther("/welcome?problem=wrong_password");
    return seeOther(
      "/",
      cookie(request, LOGIN_COOKIE, newLogin(guard), { maxAge: LOGIN_SECONDS, sameSite: "Strict" }),
      cookie(request, SANDBOX_COOKIE, "", { maxAge: 0 }),
    );
  });
}
