/** Starts the built app as a process of its own. */
import { spawn, type ChildProcess } from "node:child_process";
import { readFileSync } from "node:fs";
import { createServer, type AddressInfo } from "node:net";
import { join } from "node:path";
import { vi } from "vitest";

async function freePort(): Promise<number> {
  const probe = createServer();
  await new Promise<void>((resolve) => {
    probe.listen(0, "127.0.0.1", resolve);
  });
  const { port } = probe.address() as AddressInfo;
  await new Promise((resolve) => {
    probe.close(resolve);
  });
  return port;
}

const PROTECTION = ["APP_ENV", "GATE_SERVICE_TOKEN", "UI_PASSWORD", "SANDBOX_MODE", "CLIENT_IP_HEADER"];

export function launch(port: number, env: Record<string, string>): ChildProcess {
  const inherited = Object.entries(process.env).filter(([name]) => !PROTECTION.includes(name));
  return spawn(process.execPath, [join(import.meta.dirname, "..", ".next", "standalone", "server.js")], {
    env: {
      ...Object.fromEntries(inherited),
      NODE_ENV: "production",
      PORT: String(port),
      HOSTNAME: "127.0.0.1",
      ...env,
    },
  });
}

export interface App {
  base: string;
  output(): string;
  /** Resident memory in bytes. Linux only. */
  memory(): number;
  stop(): void;
}

export async function startApp(env: Record<string, string>): Promise<App> {
  const port = await freePort();
  const base = `http://127.0.0.1:${port}`;
  const app = launch(port, env);
  let output = "";
  app.stdout?.on("data", (chunk) => (output += chunk));
  app.stderr?.on("data", (chunk) => (output += chunk));
  await vi.waitFor(
    async () => {
      const response = await fetch(`${base}/health`).catch(() => null);
      if (!response?.ok) throw new Error(`The app is not up. Its output: ${output}`);
    },
    { timeout: 60_000, interval: 200 },
  );
  const memory = () => {
    const status = readFileSync(`/proc/${app.pid}/status`, "utf8");
    return Number(/^VmRSS:\s+(\d+) kB$/m.exec(status)?.[1]) * 1024;
  };
  return { base, output: () => output, memory, stop: () => app.kill() };
}
