"use client";

import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  BarChart3,
  Bell,
  ChevronDown,
  Command,
  LogOut,
  Menu,
  Search,
  WifiOff,
} from "lucide-react";
import { mutate } from "swr";
import { Badge } from "@/components/ui/badge";
import { Button, buttonVariants } from "@/components/ui/button";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet";
import { cn } from "@/lib/utils";
import { navigationGroups, visibleNavigationItems } from "@/lib/navigation";
import { SESSION_KEY, useDataset, useSession, type SessionPhase } from "@/components/providers";

function Brand() {
  return (
    <Link href="/overview" className="brand-lockup" aria-label="RetailMind AI overview">
      <span className="brand-mark"><BarChart3 aria-hidden="true" /></span>
      <span className="brand-name">RetailMind<span>AI</span></span>
    </Link>
  );
}

function NavigationLinks({ activeHref, onNavigate, role }: { activeHref: string; onNavigate?: () => void; role?: string }) {
  return (
    <nav className="navigation-list" aria-label="Main navigation">
      {navigationGroups.map((group) => (
        <section className="navigation-group" key={group.label} aria-label={group.label}>
          <h2 className="navigation-label">{group.label}</h2>
          <div className="navigation-items">
            {group.items.filter((item) => !item.hidden && (item.href !== "/owner-admin" || role === "owner_admin")).map(({ href, label, icon: Icon }) => {
              const active = activeHref === href;
              return (
                <Link
                  className="navigation-link"
                  data-active={active}
                  href={href}
                  key={href}
                  aria-current={active ? "page" : undefined}
                  onClick={onNavigate}
                >
                  <Icon aria-hidden="true" />
                  <span>{label}</span>
                </Link>
              );
            })}
          </div>
        </section>
      ))}
    </nav>
  );
}

function Sidebar({ activeHref, onNavigate, role }: { activeHref: string; onNavigate?: () => void; role?: string }) {
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const container = scrollRef.current;
    if (!container) return;

    // Restore scroll position
    const saved = sessionStorage.getItem("retailmind_sidebar_scroll_top");
    if (saved !== null) {
      container.scrollTop = Number(saved);
    }

    // Keep active navigation item visible smoothly
    const active = container.querySelector<HTMLElement>('[data-active="true"]');
    if (active) {
      const cRect = container.getBoundingClientRect();
      const aRect = active.getBoundingClientRect();
      if (aRect.top < cRect.top || aRect.bottom > cRect.bottom) {
        active.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
    }
  }, [activeHref]);

  const handleScroll = (e: React.UIEvent<HTMLDivElement>) => {
    sessionStorage.setItem("retailmind_sidebar_scroll_top", String(e.currentTarget.scrollTop));
  };

  return (
    <div className="sidebar-inner">
      <div className="sidebar-brand"><Brand /></div>
      <div className="sidebar-scroll" ref={scrollRef} onScroll={handleScroll}>
        <NavigationLinks activeHref={activeHref} onNavigate={onNavigate} role={role} />
      </div>
      <div className="sidebar-bottom">
        <div className="sidebar-footer">
          <span className="avatar-small">RM</span>
          <div><strong>Retail workspace</strong><span>Active Enterprise</span></div>
          <ChevronDown aria-hidden="true" />
        </div>
      </div>
    </div>
  );
}

/**
 * Branded placeholder that mirrors the dashboard layout.
 *
 * It is rendered during the session check instead of a blank full-screen
 * message, and it is also what the route prerenders, so the first paint is a
 * real app surface rather than a text gate. No workspace data is involved: the
 * shapes are layout only.
 */
function WorkspaceSkeleton({ note, announce = true }: { note: string; announce?: boolean }) {
  return (
    <div
      className="session-skeleton"
      role={announce ? "status" : undefined}
      aria-live={announce ? "polite" : undefined}
      aria-busy="true"
    >
      <span className="sr-only" aria-hidden={announce ? undefined : "true"}>{note}</span>
      <div className="skeleton-heading" aria-hidden="true">
        <span className="skeleton-line skeleton-line-xs" />
        <span className="skeleton-line skeleton-line-lg" />
        <span className="skeleton-line skeleton-line-md" />
      </div>
      <div className="skeleton-metrics" aria-hidden="true">
        {[0, 1, 2, 3].map((key) => (
          <span className="skeleton-card" key={key}>
            <span className="skeleton-line skeleton-line-xs" />
            <span className="skeleton-line skeleton-line-sm" />
            <span className="skeleton-line skeleton-line-md" />
          </span>
        ))}
      </div>
      <div className="skeleton-panels" aria-hidden="true">
        <span className="skeleton-panel" />
        <span className="skeleton-panel skeleton-panel-tall" />
      </div>
    </div>
  );
}

function SessionGate({
  phase,
  message,
  onRetry,
}: {
  phase: SessionPhase;
  message?: string;
  onRetry: () => void;
}) {
  if (phase === "error") {
    return (
      <div className="session-gate">
        <div className="session-notice session-notice-error" role="alert">
          <WifiOff aria-hidden="true" />
          <div>
            <strong>We could not confirm your session</strong>
            <p>{message || "The analytics service did not respond. It may still be starting up."}</p>
          </div>
          <div className="session-notice-actions">
            <Button variant="outline" size="sm" onClick={onRetry}>Retry session check</Button>
            <Link href="/login">Return to sign in</Link>
          </div>
        </div>
        {/* The alert above already carries the message: the placeholder must
            not also announce itself as a loading status. */}
        <WorkspaceSkeleton note="Waiting for the analytics service to respond" announce={false} />
      </div>
    );
  }

  if (phase === "waking") {
    return (
      <div className="session-gate">
        <div className="session-notice" role="status">
          <span className="session-notice-spinner" aria-hidden="true" />
          <div>
            <strong>Waking up the server…</strong>
            <p>{message || "The analytics service sleeps when idle. The first request can take up to a minute — this page will continue on its own."}</p>
          </div>
          <div className="session-notice-actions">
            <Button variant="outline" size="sm" onClick={onRetry}>Retry session check</Button>
          </div>
        </div>
        <WorkspaceSkeleton note="Waking up the analytics server" />
      </div>
    );
  }

  if (phase === "unauthenticated") {
    return (
      <div className="session-gate">
        <div className="session-notice" role="status">
          <div>
            <strong>Sign in to continue</strong>
            <p>This workspace needs a valid session. Redirecting to the sign-in page…</p>
          </div>
          <div className="session-notice-actions">
            <Link href="/login">Sign in</Link>
          </div>
        </div>
        <WorkspaceSkeleton note="Redirecting to sign in" />
      </div>
    );
  }

  return <WorkspaceSkeleton note="Loading your workspace" />;
}

export function AppShell({ children, currentHref, currentLabel }: { children: ReactNode; currentHref: string; currentLabel: string }) {
  const router = useRouter();
  const { session, sessionPhase, sessionError, retrySession } = useSession();
  const { setDataset } = useDataset();
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [loggingOut, setLoggingOut] = useState(false);
  const [logoutError, setLogoutError] = useState("");
  const retryStartedAt = useRef(0);
  // Sign-out has its own destination (the bare sign-in page). Without this the
  // cleared-session phase would race that navigation and add a `?next=` return
  // path to a page the user has deliberately left.
  const signingOut = useRef(false);

  useEffect(() => {
    if (sessionPhase === "unauthenticated" && !signingOut.current) {
      router.replace(`/login?next=${encodeURIComponent(currentHref)}`);
    }
  }, [currentHref, router, sessionPhase]);

  const results = useMemo(() => {
    const query = search.trim().toLowerCase();
    return query ? visibleNavigationItems.filter((item) => `${item.label} ${item.group}`.toLowerCase().includes(query)).slice(0, 6) : [];
  }, [search]);

  function handleSearchKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key !== "Enter" || event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (results[0]) {
      router.push(results[0].href);
      setSearch("");
      setSearchOpen(false);
    }
  }

  // Debounced in a ref: pressing Retry twice in a second must not start two
  // session checks, and the phase itself already reflects progress.
  function handleRetry() {
    if (Date.now() - retryStartedAt.current < 1000) return;
    retryStartedAt.current = Date.now();
    void retrySession();
  }

  async function handleLogout() {
    if (loggingOut) return;
    setLoggingOut(true);
    signingOut.current = true;
    setLogoutError("");
    try {
      const response = await fetch("/api/retailmind/auth/logout", { method: "POST" });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.detail || "Could not sign out. Try again.");
      setDataset(null);
      // Clear the cached session *before* navigating: leaving a signed-out user
      // in the cache would make the login page bounce straight back into the
      // workspace. `undefined` (not `null`) means "no answer yet", so the next
      // protected route starts a real check instead of sitting on a skeleton
      // with nothing in flight.
      await mutate(SESSION_KEY, undefined, { revalidate: false });
      router.replace("/login");
      // Confirm the server-side cookie is gone, so returning with Back resolves
      // to a fresh 401 and the normal sign-in redirect. Errors are already in
      // the cache, and the page is on /login by now.
      void mutate(SESSION_KEY).catch(() => undefined);
    } catch (error) {
      signingOut.current = false;
      setLogoutError(error instanceof Error ? error.message : "Could not sign out. Try again.");
    } finally {
      setLoggingOut(false);
    }
  }

  const ready = sessionPhase === "ready" && Boolean(session);
  const initials = (session?.user.full_name ?? "").split(/\s+/).filter(Boolean).map((part) => part[0]).join("").slice(0, 2).toUpperCase();

  return (
    <div className={cn("app-shell", currentHref === "/overview" && "app-shell-executive")}>
      <aside className="app-sidebar"><Sidebar activeHref={currentHref} role={session?.role} /></aside>
      <div className="workspace-frame">
        <header className="topbar">
          <div className="topbar-leading">
            <Sheet open={mobileNavOpen} onOpenChange={setMobileNavOpen}>
              <SheetTrigger render={<Button variant="ghost" size="icon" className="mobile-menu" aria-label="Open navigation" />}>
                <Menu aria-hidden="true" />
              </SheetTrigger>
              <SheetContent side="left" className={cn("mobile-sheet", currentHref === "/overview" && "mobile-sheet-executive")}>
                <SheetTitle className="sr-only">RetailMind AI navigation</SheetTitle>
                <SheetDescription className="sr-only">Navigate to an analytics workspace page.</SheetDescription>
                <Sidebar activeHref={currentHref} onNavigate={() => setMobileNavOpen(false)} role={session?.role} />
              </SheetContent>
            </Sheet>
            <div className="breadcrumb"><span>Workspace</span><span className="breadcrumb-slash">/</span><strong>{currentLabel}</strong></div>
          </div>
          <div className="topbar-actions">
            <div className="global-search-wrap">
              <Search className="search-icon" aria-hidden="true" />
              <input
                className="global-search"
                value={search}
                onChange={(event) => { setSearch(event.target.value); setSearchOpen(true); }}
                onFocus={() => setSearchOpen(true)}
                onKeyDown={handleSearchKeyDown}
                onBlur={() => window.setTimeout(() => setSearchOpen(false), 140)}
                placeholder="Search workspace"
                role="combobox"
                aria-label="Search workspace pages"
                aria-autocomplete="list"
                aria-controls="workspace-search-results"
                aria-expanded={searchOpen && results.length > 0}
              />
              <span className="search-shortcut"><Command aria-hidden="true" /> K</span>
              {searchOpen && results.length > 0 ? (
                <div id="workspace-search-results" className="search-results" role="listbox" aria-label="Workspace pages">
                  {results.map((item) => {
                    const Icon = item.icon;
                    return <Link href={item.href} className="search-result" key={item.href} role="option" onMouseDown={() => { setSearch(""); setSearchOpen(false); }}><Icon aria-hidden="true" /><span>{item.label}</span><small>{item.group}</small></Link>;
                  })}
                </div>
              ) : null}
            </div>
            <Link href="/smart-alerts" className={cn(buttonVariants({ variant: "ghost", size: "icon" }), "topbar-icon-button")} aria-label="Open smart alerts"><Bell aria-hidden="true" /><span className="notification-dot" /></Link>
            {ready ? (
              <Link href="/profile" className="profile-button" aria-label="Open user profile">
                <span className="profile-avatar">{initials || "RM"}</span>
                <span className="profile-name">{session?.user.full_name || "My account"}</span>
                <ChevronDown aria-hidden="true" />
              </Link>
            ) : (
              <span className="profile-button profile-button-loading" aria-hidden="true">
                <span className="profile-avatar profile-avatar-loading" />
                <span className="profile-name">Loading account…</span>
                <ChevronDown aria-hidden="true" />
              </span>
            )}
            <Button variant="ghost" size="icon" className="topbar-icon-button" aria-label="Sign out" title="Sign out" disabled={loggingOut || !ready} onClick={handleLogout}><LogOut aria-hidden="true" /></Button>
          </div>
        </header>
        <main className="workspace-content" aria-busy={!ready}>
          {logoutError ? <div className="backend-notice" role="alert">{logoutError}</div> : null}
          {ready ? children : (
            <SessionGate
              phase={sessionPhase}
              message={sessionError?.message}
              onRetry={handleRetry}
            />
          )}
        </main>
        <footer className="workspace-footer"><span>RetailMind AI</span><span>Intelligent Universal Business Analytics Platform</span><Badge variant="outline">Preview</Badge></footer>
      </div>
    </div>
  );
}
