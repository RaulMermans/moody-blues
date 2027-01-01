"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { Suspense } from "react";

const PRIMARY_NAV = [
  { href: "/", label: "Overview", match: (p: string) => p === "/" },
  { href: "/connections", label: "Connections", match: (p: string) => p.startsWith("/connections") },
  { href: "/campaigns", label: "Campaigns", match: (p: string) => p.startsWith("/campaigns") },
  {
    href: "/findings",
    label: "Findings",
    match: (p: string) => p.startsWith("/findings") || p.startsWith("/investigations"),
  },
  {
    href: "/evidence",
    label: "Evidence",
    match: (p: string) => p.startsWith("/evidence") || p.startsWith("/containment"),
  },
  {
    href: "/settings",
    label: "Settings",
    match: (p: string) => p.startsWith("/settings") || p.startsWith("/operator"),
  },
] as const;

function NavLinks({ pathname }: { pathname: string | null }) {
  return (
    <nav
      aria-label="Main"
      className="-mx-4 flex w-[calc(100%+2rem)] items-center gap-x-1 overflow-x-auto px-4 text-[13px] [scrollbar-width:none] sm:mx-0 sm:w-auto sm:gap-x-2 sm:overflow-visible sm:px-0 sm:text-sm"
    >
      {PRIMARY_NAV.map((item) => {
        const active = pathname !== null && item.match(pathname);
        return (
          <Link
            key={item.href}
            href={item.href}
            aria-current={active ? "page" : undefined}
            className={`inline-flex min-h-11 shrink-0 items-center whitespace-nowrap border-b-2 px-2.5 transition-colors ${
              active
                ? "border-foreground font-medium text-foreground"
                : "border-transparent text-muted hover:text-foreground"
            }`}
          >
            {item.label}
          </Link>
        );
      })}
    </nav>
  );
}

function ActiveNavLinks() {
  const pathname = usePathname();
  return <NavLinks pathname={pathname} />;
}

export function SiteHeader() {
  return (
    <header className="z-30 border-b border-line bg-background sm:sticky sm:top-0">
      <div className="mx-auto flex w-full max-w-6xl flex-wrap items-center justify-between gap-x-6 gap-y-1 px-4 sm:px-6">
        <Link href="/" className="rf-wordmark shrink-0">
          MOODY BLUES
        </Link>
        <Suspense fallback={<NavLinks pathname={null} />}>
          <ActiveNavLinks />
        </Suspense>
      </div>
    </header>
  );
}
