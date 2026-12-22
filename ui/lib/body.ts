import { GateError } from "./errors";

const tooLarge = () => new GateError("invalid", 413, "The request is too large.");

/**
 * Reads a request body of at most `max` bytes. It counts what arrives, because a chunked
 * request does not say how long it is and would otherwise fill the memory.
 */
export async function readBody(request: Request, max: number): Promise<Uint8Array<ArrayBuffer>> {
  if (Number(request.headers.get("Content-Length") ?? 0) > max) throw tooLarge();
  const body = new Uint8Array(max);
  let size = 0;
  if (!request.body) return new Uint8Array(0);
  const reader = request.body.getReader();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    if (size + value.length > max) {
      // Not awaited: the sender decides when a cancelled upload ends.
      reader.cancel().catch(() => {});
      throw tooLarge();
    }
    body.set(value, size);
    size += value.length;
  }
  return body.slice(0, size);
}
