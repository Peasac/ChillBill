/** Helpers for server components. */
import { cookies, headers } from "next/headers";
import type { Check } from "./contracts";
import { GateError } from "./errors";
import { readGate } from "./gate";
import { resolveSession, SESSION_COOKIE } from "./session";

export type Result<T> = { ok: true; data: T } | { ok: false; error: GateError };

export async function pageSession(): Promise<string> {
  return resolveSession(await headers(), (await cookies()).get(SESSION_COOKIE)?.value);
}

export async function load<T>(path: string, check: Check<T>): Promise<Result<T>> {
  try {
    return { ok: true, data: await readGate(path, await pageSession(), check) };
  } catch (error) {
    if (error instanceof GateError) return { ok: false, error };
    throw error;
  }
}

/** First value of a query parameter. */
export function param(value: string | string[] | undefined): string | undefined {
  return Array.isArray(value) ? value[0] : value;
}
