"use client";

import React from "react";
import Navbar, { ThemeIconButton } from "@/components/Navbar";
import { loadDashboardSnapshot, promoteUserRole } from "@/hooks/useAuth";

export default function DashboardPage() {
  async function refreshState(): Promise<void> {
    await loadDashboardSnapshot();
  }

  async function handlePromote(userId: string): Promise<void> {
    await promoteUserRole(userId, "admin");
    await refreshState();
  }

  function handleThemeChange(_nextTheme: "light" | "dark"): void {
    return;
  }

  function handleSignOut(): void {
    return;
  }

  return (
    <section data-testid="dashboard-page">
      <Navbar
        user={null}
        activePath="/dashboard"
        theme="dark"
        onToggleTheme={handleThemeChange}
        onSignOut={handleSignOut}
      />
      <ThemeIconButton
        theme="dark"
        size="sm"
        onToggleTheme={handleThemeChange}
      />
      <button type="button" onClick={() => handlePromote("u-2")}>
        Promote Viewer
      </button>
    </section>
  );
}
