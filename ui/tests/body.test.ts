import { expect, test } from "vitest";
import { NextRequest } from "next/server";
import { readBody } from "@/lib/body";
import { readField } from "@/lib/forms";

const FORM = { "Content-Type": "application/x-www-form-urlencoded" };

/** A chunked request, which has no Content-Length. */
function chunked(chunk: string, count: number) {
  const sent = { chunks: 0 };
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (sent.chunks === count) return controller.close();
      sent.chunks += 1;
      controller.enqueue(new TextEncoder().encode(chunk));
    },
  });
  const init = { method: "POST", headers: FORM, body, duplex: "half" as const };
  return { request: new NextRequest("http://ui.test/api/login", init), sent };
}

test("a long body without a length is refused before it is read", async () => {
  const { request, sent } = chunked("x".repeat(1000), 100_000);
  await expect(readField(request, "password")).rejects.toMatchObject({ status: 413 });
  expect(sent.chunks).toBeLessThan(20);
});

test("a declared length over the limit is refused", async () => {
  const request = new Request("http://ui.test", { method: "POST", body: "x", headers: { "Content-Length": "999" } });
  await expect(readBody(request, 10)).rejects.toMatchObject({ status: 413 });
});

test("a body up to the limit is read whole", async () => {
  expect(await readField(chunked("password=a%20b", 1).request, "password")).toBe("a b");
  expect(await readField(chunked("a", 3).request, "password")).toBe("");
  expect(await readBody(chunked("12345", 2).request, 10)).toHaveLength(10);
  await expect(readBody(chunked("12345", 2).request, 9)).rejects.toMatchObject({ status: 413 });
  expect(await readBody(new Request("http://ui.test"), 10)).toHaveLength(0);
});

test("multipart forms still work", async () => {
  const form = new FormData();
  form.set("password", "secret words");
  const request = new NextRequest("http://ui.test", { method: "POST", body: form });
  expect(await readField(request, "password")).toBe("secret words");
});
