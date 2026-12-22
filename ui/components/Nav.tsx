"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

const LINKS = [
  { href: "/", label: "Inbox", owns: "/approvals" },
  { href: "/audit", label: "Audit log", owns: "/audit" },
  { href: "/metrics", label: "Metrics", owns: "/metrics" },
];

export function Nav() {
  const path = usePathname();
  return (
    <nav aria-label="Main">
      {LINKS.map(({ href, label, owns }) => (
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
