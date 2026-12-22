import type { NextRequest } from "next/server";
import { DEFAULT_SESSION } from "@/lib/contracts";
import { GateError } from "@/lib/errors";
import { mayUse } from "@/lib/access";
import { cookie, readField, seeOther } from "@/lib/forms";
import { answer, assertSameOrigin } from "@/lib/proxy";
import { isSessionId, SESSION_COOKIE } from "@/lib/session";

/** Target of the session switcher, a plain HTML form. An empty value means the default. */
export function POST(request: NextRequest) {
  return answer(async () => {
    assertSameOrigin(request);
    const session = (await readField(request, "session")).trim() || DEFAULT_SESSION;
    if (!isSessionId(session)) throw new GateError("invalid", 400, "The session ID is not valid.");
    mayUse(session, (name) => request.cookies.get(name)?.value);
    return seeOther("/", cookie(request, SESSION_COOKIE, session));
  });
}
