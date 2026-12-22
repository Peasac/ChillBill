"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

const LINKS = [
  { href: "/", label: "Inbox", owns: "/approvals" },
  { href: "/audit", label: "Audit log", owns: "/audit" },
  { href: "/metrics", label: "Metrics", owns: "/metrics" },
];

const DEMO = { href: "/demo", label: "Demo", owns: "/demo" };

export function Nav({ demo = false }: { demo?: boolean }) {
  const path = usePathname();
  return (
    <nav aria-label="Main">
      {(demo ? [DEMO, ...LINKS] : LINKS).map(({ href, label, owns }) => (
        <Link
          key={href}
          href={href}
          aria-current={path === href ? "page" : path.startsWith(owns) ? "true" : undefined}
        >
          {label}
        </Link>
      ))}
    </nav>
  );
}
