"use client";

import React from "react";
import { type UserSummary } from "@/lib/apiClient";

/** Props for the top-level product brand badge inside Navbar. */
export interface BrandBadgeProps {
  title: string;
  environmentLabel: string;
  compact?: boolean;
}

/** Displays app name alongside deployment environment pill. */
export function BrandBadge({
  title,
  environmentLabel,
  compact = false,
}: BrandBadgeProps) {
  const badgeStyle = compact
    ? "inline-flex items-center gap-1 text-xs font-semibold"
    : "inline-flex items-center gap-2 text-sm font-bold";

  const envTone =
    environmentLabel === "production"
      ? "bg-emerald-600 text-white px-2 py-0.5 rounded"
      : "bg-amber-500 text-slate-900 px-2 py-0.5 rounded";

  return (
    <div className={badgeStyle} data-testid="brand-badge">
      <span className="h-3 w-3 rounded-full bg-indigo-500" aria-hidden="true" />
      <span>{title}</span>
      <span className={envTone}>{environmentLabel}</span>
    </div>
  );
}

/** Props for NavRouteItem representing a single navigation bar link. */
export interface NavRouteItem {
  href: string;
  label: string;
  requiresAdmin?: boolean;
}

/** Props for NavLinks list component. */
export interface NavLinksProps {
  items: NavRouteItem[];
  activePath: string;
  isAdmin: boolean;
  onNavigate?: (href: string) => void;
}

const DEFAULT_ROUTE_STYLES = {
  base: "px-3 py-1.5 rounded-md text-sm transition-colors",
  active: "bg-indigo-600 text-white font-medium",
  idle: "text-slate-600 hover:bg-slate-100",
};

/** Renders visible navigation links filtered by admin RBAC status. */
export function NavLinks({
  items,
  activePath,
  isAdmin,
  onNavigate,
}: NavLinksProps) {
  const visibleItems = items.filter((item) => {
    if (item.requiresAdmin && !isAdmin) {
      return false;
    }
    return true;
  });

  function handleClick(
    event: React.MouseEvent<HTMLAnchorElement>,
    href: string,
  ): void {
    if (onNavigate) {
      event.preventDefault();
      onNavigate(href);
    }
  }

  return (
    <nav aria-label="Primary Navigation" className="flex items-center gap-2">
      {visibleItems.map((item) => {
        const isCurrent = activePath === item.href;
        const itemClass = `${DEFAULT_ROUTE_STYLES.base} ${
          isCurrent ? DEFAULT_ROUTE_STYLES.active : DEFAULT_ROUTE_STYLES.idle
        }`;
        return (
          <a
            key={item.href}
            href={item.href}
            className={itemClass}
            aria-current={isCurrent ? "page" : undefined}
            onClick={(e) => handleClick(e, item.href)}
          >
            {item.label}
          </a>
        );
      })}
    </nav>
  );
}

/** Props for the authenticated user account badge and audit actions. */
export interface UserMenuProps {
  user: UserSummary | null;
  pendingOrdersCount: number;
  onSignOut: () => void;
  onInspectAuditLog?: () => void;
}

/** Map raw backend role slug into display label. */
function formatRoleLabel(role: string): string {
  const normalized = role.trim().toLowerCase();
  if (normalized === "admin") {
    return "Administrator";
  }
  if (normalized === "editor") {
    return "Editor";
  }
  if (normalized === "viewer") {
    return "Viewer";
  }
  return "Guest";
}

function getInitials(email: string): string {
  const local = email.split("@")[0] ?? "user";
  const parts = local.split(/[._-]/).filter(Boolean);
  if (parts.length >= 2) {
    return `${parts[0][0] ?? ""}${parts[1][0] ?? ""}`.toUpperCase();
  }
  return local.slice(0, 2).toUpperCase();
}

export function UserMenu({
  user,
  pendingOrdersCount,
  onSignOut,
  onInspectAuditLog,
}: UserMenuProps) {
  if (!user) {
    return (
      <div className="flex items-center gap-2" data-testid="user-menu-anon">
        <span className="text-xs text-slate-500">Signed out</span>
        <a
          href="/login"
          className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium"
        >
          Sign in
        </a>
      </div>
    );
  }

  const initials = getInitials(user.email);
  const roleLabel = formatRoleLabel(user.role);
  const canAudit = user.role === "admin" && Boolean(onInspectAuditLog);

  return (
    <div className="flex items-center gap-3" data-testid="user-menu-auth">
      <div className="flex items-center gap-2">
        <span
          className="inline-flex h-7 w-7 items-center justify-center rounded-full bg-indigo-100 text-xs font-bold text-indigo-800"
          aria-hidden="true"
        >
          {initials}
        </span>
        <div className="flex flex-col leading-tight">
          <span className="text-xs font-medium text-slate-800">{user.email}</span>
          <span className="text-[11px] text-slate-500">
            {roleLabel} · {pendingOrdersCount} open
          </span>
        </div>
      </div>

      {canAudit ? (
        <button
          type="button"
          onClick={onInspectAuditLog}
          className="rounded bg-slate-200 px-2 py-1 text-xs font-medium text-slate-700"
        >
          Audit
        </button>
      ) : null}

      <button
        type="button"
        onClick={onSignOut}
        className="rounded border border-rose-200 px-2 py-1 text-xs text-rose-700 hover:bg-rose-50"
      >
        Sign out
      </button>
    </div>
  );
}

/**
 * Props for ThemeIconButton controlling light/dark palette toggle.
 * Intentionally separated from global navbar state so theme swaps stay local.
 */
export interface ThemeIconButtonProps {
  theme: "light" | "dark";
  size?: "sm" | "md";
  disabled?: boolean;
  onToggleTheme: (nextTheme: "light" | "dark") => void;
}

/** Interactive button toggling between light and dark workspace themes. */
export function ThemeIconButton({
  theme,
  size = "md",
  disabled = false,
  onToggleTheme,
}: ThemeIconButtonProps) {
  const nextTheme: "light" | "dark" = theme === "light" ? "dark" : "light";
  const iconGlyph = theme === "light" ? "SUN" : "MOON";
  const sizeClass = size === "sm" ? "h-7 w-7 text-xs" : "h-9 w-9 text-sm";

  return (
    <button
      type="button"
      disabled={disabled}
      aria-label={`Switch theme to ${nextTheme}`}
      data-testid="theme-icon-button"
      onClick={() => onToggleTheme(nextTheme)}
      className={`inline-flex items-center justify-center rounded border ${sizeClass}`}
    >
      <span>{iconGlyph}</span>
    </button>
  );
}

export interface NavbarProps {
  user: UserSummary | null;
  activePath: string;
  pendingOrdersCount?: number;
  environmentLabel?: string;
  theme?: "light" | "dark";
  navItems?: NavRouteItem[];
  onToggleTheme: (nextTheme: "light" | "dark") => void;
  onSignOut: () => void;
  onNavigate?: (href: string) => void;
  onInspectAuditLog?: () => void;
}

const DEFAULT_NAV_ITEMS: NavRouteItem[] = [
  { href: "/dashboard", label: "Dashboard" },
  { href: "/orders", label: "Orders" },
  { href: "/admin", label: "RBAC Admin", requiresAdmin: true },
];

/** Navigation bar shell composing brand badge, links, theme toggle, and user menu. */
export default function Navbar({
  user,
  activePath,
  pendingOrdersCount = 0,
  environmentLabel = "staging",
  theme = "light",
  navItems = DEFAULT_NAV_ITEMS,
  onToggleTheme,
  onSignOut,
  onNavigate,
  onInspectAuditLog,
}: NavbarProps) {
  const isAdmin = user?.role === "admin";
  const headerClass =
    theme === "dark"
      ? "flex w-full items-center justify-between bg-slate-900 px-6 py-3 text-white"
      : "flex w-full items-center justify-between bg-white px-6 py-3 text-slate-900";
  const subtitle = isAdmin ? "RBAC Console (Admin)" : "RBAC Console";

  return (
    <header className={headerClass} data-testid="app-navbar">
      <div className="flex items-center gap-6">
        <BrandBadge title={subtitle} environmentLabel={environmentLabel} />
        <NavLinks
          items={navItems}
          activePath={activePath}
          isAdmin={isAdmin}
          onNavigate={onNavigate}
        />
      </div>

      <div className="flex items-center gap-4">
        <ThemeIconButton
          theme={theme}
          size="md"
          onToggleTheme={onToggleTheme}
        />
        <UserMenu
          user={user}
          pendingOrdersCount={pendingOrdersCount}
          onSignOut={onSignOut}
          onInspectAuditLog={onInspectAuditLog}
        />
      </div>
    </header>
  );
}
