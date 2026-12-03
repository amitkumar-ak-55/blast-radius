import { vi } from "vitest";
import { loadDashboardSnapshot, promoteUserRole } from "@/hooks/useAuth";

vi.mock("@/lib/apiClient", () => ({
  fetchCurrentUser: async () => ({ id: "u-1", email: "admin@example.com", role: "admin" }),
  fetchOrders: async () => [],
  fetchAdminUsers: async () => [],
  updateAdminUserRole: async (userId: string, role: string) => ({
    id: userId,
    email: `${userId}@example.com`,
    role,
  }),
}));

export async function testDashboardSnapshotAndPromote(): Promise<boolean> {
  const snap = await loadDashboardSnapshot();
  const updated = await promoteUserRole("u-2", "editor");
  return snap.isAdmin && updated.role === "editor";
}
