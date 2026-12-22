"use client";

export default function ErrorPage({ reset }: { reset: () => void }) {
  return (
    <div className="notice critical" role="alert">
      <h1>Something went wrong</h1>
      <p>This page failed to render.</p>
      <button type="button" onClick={reset}>
        Try again
      </button>
    </div>
  );
}
