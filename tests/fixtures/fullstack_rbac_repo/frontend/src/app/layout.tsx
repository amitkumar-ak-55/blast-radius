import React from "react";
import Navbar from "@/components/Navbar";
import type { UserSummary } from "@/lib/apiClient";

export interface RootLayoutProps {
  children: React.ReactNode;
  user?: UserSummary | null;
}

export default function RootLayout({ children, user = null }: RootLayoutProps) {
  function handleThemeToggle(_nextTheme: "light" | "dark"): void {
    return;
  }

  function handleSignOut(): void {
    return;
  }

  return (
    <html lang="en">
      <body>
        <Navbar
          user={user}
          activePath="/dashboard"
          theme="light"
          onToggleTheme={handleThemeToggle}
          onSignOut={handleSignOut}
        />
        <main>{children}</main>
      </body>
    </html>
  );
}
