import type { Metadata } from "next";
import { redirect } from "next/navigation";
import { protection } from "@/lib/access";
import { param } from "@/lib/page";
import { problemText } from "@/lib/public";

export const metadata: Metadata = { title: "Welcome" };
/** Reads the settings at run time, not during the build. */
export const dynamic = "force-dynamic";

export default async function Welcome({ searchParams }: PageProps<"/welcome">) {
  const guard = protection();
  if (!guard) redirect("/");
  const problem = problemText(param((await searchParams).problem));
  return (
    <>
      <div className="title">
        <div>
          <h1>ChillBill</h1>
          <p className="muted">A gate that checks what accounts-payable agents want to commit.</p>
        </div>
      </div>
      {problem && (
        <p className="notice warning" role="alert">
          {problem}
        </p>
      )}
      <div className="charts">
        {guard.sandbox && (
          <section className="card">
            <h2>Try it in a sandbox</h2>
            <p>
              You get invented invoices of your own for 30 minutes. Let the clerk work on one, see
              what the gate decides, and approve or reject what it holds. Then everything is
              deleted.
            </p>
            <form method="post" action="/api/sandbox">
              <button type="submit" name="action" value="start" className="primary">
                Start a sandbox
              </button>
            </form>
          </section>
        )}
        <section className="card">
          <h2>Log in as an approver</h2>
          <form method="post" action="/api/login" className="row">
            <label htmlFor="password">Password</label>
            <input
              id="password"
              name="password"
              type="password"
              required
              maxLength={200}
              autoComplete="current-password"
            />
            <button type="submit">Log in</button>
          </form>
        </section>
      </div>
    </>
  );
}
