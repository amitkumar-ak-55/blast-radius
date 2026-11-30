import { UserService } from "./userService";
import { formatEmail } from "@/utils";

export async function testUserServiceSave() {
  const svc = new UserService();
  const normalized = formatEmail("Test@Example.COM");
  return svc.save({ id: "u1", email: normalized });
}
