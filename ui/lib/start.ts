import { problems } from "./access";

/** Ends the process if the settings are unsafe, instead of serving an open inbox. */
export function refuseUnsafeStart(): void {
  const wrong = problems(process.env);
  if (wrong.length === 0) return;
  console.error(`The UI does not start: ${wrong.join("; ")}.`);
  process.exit(1);
}
