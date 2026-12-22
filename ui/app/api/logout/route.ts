import type { NextRequest } from "next/server";
import { endLogin, LOGIN_COOKIE } from "@/lib/access";
import { cookie, logEvent, publicForm, seeOther } from "@/lib/forms";
import { SESSION_COOKIE } from "@/lib/session";

export function POST(request: NextRequest) {
  return publicForm(request, "/welcome", async (guard) => {
    endLogin(guard, request.cookies.get(LOGIN_COOKIE)?.value);
    logEvent("logout");
    return seeOther(
      "/welcome",
      cookie(request, LOGIN_COOKIE, "", { maxAge: 0, sameSite: "Strict" }),
      cookie(request, SESSION_COOKIE, "", { maxAge: 0 }),
    );
  });
}
