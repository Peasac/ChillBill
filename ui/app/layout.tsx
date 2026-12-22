import type { Metadata } from "next";
import Link from "next/link";
import { Nav } from "@/components/Nav";
import { DEFAULT_SESSION } from "@/lib/contracts";
import { pageSession } from "@/lib/page";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "Inbox | ChillBill", template: "%s | ChillBill" },
  description: "Review what accounts-payable agents want to commit.",
};

export default async function Layout({ children }: { children: React.ReactNode }) {
  const session = await pageSession().catch(() => DEFAULT_SESSION);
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
          <Nav />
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
        </header>
        <main id="main" tabIndex={-1}>
          {children}
        </main>
      </body>
    </html>
  );
}
