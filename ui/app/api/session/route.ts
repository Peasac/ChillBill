import type { NextRequest } from "next/server";
import { DEFAULT_SESSION } from "@/lib/contracts";
import { GateError } from "@/lib/errors";
import { answer, assertSameOrigin } from "@/lib/proxy";
import { isSessionId, SESSION_COOKIE } from "@/lib/session";

const FORM = /^(application\/x-www-form-urlencoded|multipart\/form-data)\b/i;

async function readForm(request: NextRequest): Promise<FormData> {
  if (!FORM.test(request.headers.get("Content-Type") ?? "")) {
    throw new GateError("invalid", 415, "Send the session as a form.");
  }
  try {
    return await request.formData();
  } catch {
    throw new GateError("invalid", 400, "The form could not be read.");
  }
}

/** Target of the session switcher, a plain HTML form. An empty value means the default. */
export function POST(request: NextRequest) {
  return answer(async () => {
    assertSameOrigin(request);
    const entered = (await readForm(request)).get("session");
    const session = (typeof entered === "string" && entered.trim()) || DEFAULT_SESSION;
    if (!isSessionId(session)) throw new GateError("invalid", 400, "The session ID is not valid.");
    const secure = request.headers.get("X-Forwarded-Proto") === "https" ? "; Secure" : "";
    return new Response(null, {
      status: 303,
      headers: {
        Location: "/",
        "Set-Cookie": `${SESSION_COOKIE}=${session}; Path=/; HttpOnly; SameSite=Lax${secure}`,
      },
    });
  });
}
