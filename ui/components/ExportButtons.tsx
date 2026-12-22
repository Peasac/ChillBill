"use client";

import { useState } from "react";
import { isDict, SESSION_HEADER } from "@/lib/contracts";

type Format = "jsonl" | "pdf";

function save(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

export function ExportButtons({ session }: { session: string }) {
  const [busy, setBusy] = useState<Format | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function download(format: Format) {
    setBusy(format);
    setError(null);
    try {
      const response = await fetch(`/api/audit/export?format=${format}`, {
        headers: { [SESSION_HEADER]: session },
      });
      if (!response.ok) {
        const body: unknown = await response.json().catch(() => null);
        const detail = isDict(body) && isDict(body.error) ? body.error.message : null;
        throw new Error(typeof detail === "string" ? detail : `HTTP ${response.status}`);
      }
      save(await response.blob(), `chillbill-audit-${session.replaceAll(":", "_")}.${format}`);
    } catch (reason) {
      setError(`Export failed. ${reason instanceof Error ? reason.message : ""}`);
    } finally {
      setBusy(null);
    }
  }

  return (
    <div>
      <div className="row">
        {(["jsonl", "pdf"] as const).map((format) => (
          <button
            key={format}
            type="button"
            disabled={busy !== null}
            onClick={() => download(format)}
          >
            {busy === format ? "Exporting…" : `Export ${format.toUpperCase()}`}
          </button>
        ))}
      </div>
      <div role="alert">{error && <p className="error-text">{error}</p>}</div>
    </div>
  );
}
