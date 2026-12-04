import {
  fetchAdminUsers,
  fetchCurrentUser,
  fetchOrders,
  loginRequest,
  updateAdminUserRole,
  type OrderSummary,
  type UserSummary,
} from "@/lib/apiClient";

export interface AuthSnapshot {
  currentUser: UserSummary | null;
  orders: OrderSummary[];
  managedUsers: UserSummary[];
  isAdmin: boolean;
}

export async function loadDashboardSnapshot(): Promise<AuthSnapshot> {
  const currentUser = await fetchCurrentUser();
  const orders = await fetchOrders();
  const isAdmin = currentUser.role === "admin";
  const managedUsers = isAdmin ? await fetchAdminUsers() : [];
  return {
    currentUser,
    orders,
    managedUsers,
    isAdmin,
  };
}

export async function signInWithCredentials(
  email: string,
  password: string,
): Promise<UserSummary> {
  return loginRequest(email, password);
}

export async function promoteUserRole(
  userId: string,
  role: string,
): Promise<UserSummary> {
  return updateAdminUserRole(userId, role);
}
