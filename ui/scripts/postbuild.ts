// `output: "standalone"` leaves static assets out. Copying them in makes
// .next/standalone runnable on its own: `node .next/standalone/server.js`.
import { cpSync } from "node:fs";
import { join } from "node:path";

const next = join(import.meta.dirname, "..", ".next");
cpSync(join(next, "static"), join(next, "standalone", ".next", "static"), { recursive: true });
