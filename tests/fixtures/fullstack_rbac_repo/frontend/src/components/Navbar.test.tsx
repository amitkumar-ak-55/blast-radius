import { vi } from "vitest";
import Navbar, { ThemeIconButton } from "@/components/Navbar";

vi.mock("@/lib/apiClient", () => ({
  fetchCurrentUser: async () => ({ id: "u-1", email: "admin@example.com", role: "admin" }),
}));

export function runNavbarSpec(): boolean {
  const toggled: string[] = [];
  const btn = ThemeIconButton({
    theme: "light",
    size: "md",
    onToggleTheme: (next) => toggled.push(next),
  });
  const bar = Navbar({
    user: { id: "u-1", email: "admin@example.com", role: "admin" },
    activePath: "/dashboard",
    theme: "light",
    onToggleTheme: (next) => toggled.push(next),
    onSignOut: () => undefined,
  });
  return Boolean(btn) && Boolean(bar);
}
