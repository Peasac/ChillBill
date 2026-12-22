import type { NextConfig } from "next";

const dev = process.env.NODE_ENV === "development";

// Next injects inline bootstrap scripts, so script-src needs 'unsafe-inline'. All data is
// rendered as text by React, and connect-src keeps the browser on this origin.
const csp = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "connect-src 'self'",
  "object-src 'none'",
  "base-uri 'none'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join("; ");

const config: NextConfig = {
  output: "standalone",
  outputFileTracingRoot: import.meta.dirname,
  turbopack: { root: import.meta.dirname },
  poweredByHeader: false,
  // Next.js buffers this much of every request that `proxy.ts` matches, before a route can
  // refuse it. The default of 10 MB would let a few uploads fill the memory. It must stay
  // above MAX_DECISION in `lib/proxy.ts`, so that a route sees that a body is too large.
  experimental: { proxyClientMaxBodySize: 100_000 },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "Content-Security-Policy", value: csp },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "same-origin" },
        ],
      },
    ];
  },
};

export default config;
