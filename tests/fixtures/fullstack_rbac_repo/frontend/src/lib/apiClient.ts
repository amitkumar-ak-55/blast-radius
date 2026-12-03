import axios from "axios";

export interface UserSummary {
  id: string;
  email: string;
  role: string;
}

export interface OrderSummary {
  id: string;
  owner_id: string;
  total_cents: number;
  status: string;
}

export const apiClient = axios.create({
  baseURL: "/api/v1",
  headers: { "Content-Type": "application/json" },
});

export async function loginRequest(email: string, password: string): Promise<UserSummary> {
  const res = await apiClient.post<UserSummary>("/auth/login", { email, password });
  return res.data;
}

export async function fetchCurrentUser(): Promise<UserSummary> {
  const res = await apiClient.get<UserSummary>("/auth/me");
  return res.data;
}

export async function fetchOrders(): Promise<OrderSummary[]> {
  const res = await apiClient.get<OrderSummary[]>("/orders");
  return res.data;
}

export async function cancelOrderById(orderId: string): Promise<OrderSummary> {
  const res = await apiClient.post<OrderSummary>(`/orders/${orderId}/cancel`);
  return res.data;
}

export async function fetchAdminUsers(): Promise<UserSummary[]> {
  const res = await apiClient.get<UserSummary[]>("/admin/users");
  return res.data;
}

export async function updateAdminUserRole(
  userId: string,
  role: string,
): Promise<UserSummary> {
  const res = await apiClient.post<UserSummary>(`/admin/users/${userId}/role`, { role });
  return res.data;
}

export async function fetchAdminStats(): Promise<Record<string, number>> {
  const res = await apiClient.get<Record<string, number>>("/admin/stats");
  return res.data;
}
