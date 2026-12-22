import type { Metadata } from "next";
import Link from "next/link";
import { Nav } from "@/components/Nav";
import { DEFAULT_SESSION } from "@/lib/contracts";
import type { Access } from "@/lib/access";
import { GateError } from "@/lib/errors";
import { formatTime } from "@/lib/format";
import { pageAccess } from "@/lib/page";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "Inbox | ChillBill", template: "%s | ChillBill" },
  description: "Review what accounts-payable agents want to commit.",
};

export default async function Layout({ children }: { children: React.ReactNode }) {
  const access = await pageAccess().catch((error: unknown): Access | null =>
    error instanceof GateError && error.code === "login_required"
      ? null
      : { session: DEFAULT_SESSION, via: "open" },
  );
  const session = access?.session;
  return (
    <html lang="en">
      <body>
        <a className="skip" href="#main">
          Skip to content
        </a>
        <header className="top">
          <Link href="/" className="brand">
            ChillBill
          </Link>
          {access && <Nav demo={access.via === "sandbox"} />}
          {access?.via === "sandbox" && (
            <form className="session" method="post" action="/api/sandbox">
              <span>Your sandbox, until {formatTime(access.until)}</span>
              <button type="submit" name="action" value="start">
                Start over
              </button>
              <button type="submit" name="action" value="leave">
                Leave
              </button>
            </form>
          )}
          {(access?.via === "open" || access?.via === "password") && (
            <form className="session" method="post" action="/api/session">
              <label htmlFor="session">Session</label>
              <input
                key={session}
                id="session"
                name="session"
                defaultValue={session}
                maxLength={128}
                pattern="[A-Za-z0-9_.:\-]*"
                title="Letters, digits and _ . : - only"
                spellCheck={false}
                autoComplete="off"
              />
              <button type="submit">Switch</button>
            </form>
          )}
          {access?.via === "password" && (
            <form method="post" action="/api/logout">
              <button type="submit">Log out</button>
            </form>
          )}
        </header>
        <main id="main" tabIndex={-1}>
          {children}
        </main>
      </body>
    </html>
  );
}
