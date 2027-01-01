import Link from "next/link";

export function SiteFooter() {
  return (
    <footer className="mt-auto border-t border-line bg-background">
      <div className="mx-auto flex w-full max-w-6xl flex-wrap items-center justify-between gap-4 px-4 py-6 text-xs text-faint sm:px-6">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span className="font-mono uppercase tracking-[0.14em] text-muted">MOODY BLUES</span>
          <span>Controlled fault injection &amp; independent verification for AI agents</span>
        </div>
        <nav aria-label="Footer" className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <Link href="/containment" className="hover:text-foreground">
            Containment
          </Link>
          <Link href="/operator" className="hover:text-foreground">
            Operator console
          </Link>
          <Link href="/certificate" className="hover:text-foreground">
            Certificate
          </Link>
          <a
            href="https://github.com/RaulMermans/moody-blues"
            className="hover:text-foreground"
            rel="noreferrer"
          >
            GitHub
          </a>
        </nav>
      </div>
    </footer>
  );
}
