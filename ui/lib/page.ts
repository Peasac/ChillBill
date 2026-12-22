/** Helpers for server components. */
import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import { resolveAccess, type Access } from "./access";
import type { Check } from "./contracts";
import { GateError } from "./errors";
import { readGate } from "./gate";

export type Result<T> = { ok: true; data: T } | { ok: false; error: GateError };

export async function pageAccess(): Promise<Access> {
  const jar = await cookies();
  return resolveAccess(await headers(), (name) => jar.get(name)?.value);
}

/** The session to show. Visitors without access are sent to the entrance. */
export async function pageSession(): Promise<string> {
  try {
    return (await pageAccess()).session;
  } catch (error) {
    if (error instanceof GateError && error.code === "login_required") redirect("/welcome");
    throw error;
  }
}

export async function load<T>(path: string, check: Check<T>): Promise<Result<T>> {
  try {
    return { ok: true, data: await readGate(path, await pageSession(), check) };
  } catch (error) {
    if (error instanceof GateError && error.code === "sandbox_ended") {
      redirect("/welcome?problem=sandbox_ended");
    }
    if (error instanceof GateError) return { ok: false, error };
    throw error;
  }
}

/** First value of a query parameter. */
export function param(value: string | string[] | undefined): string | undefined {
  return Array.isArray(value) ? value[0] : value;
}
