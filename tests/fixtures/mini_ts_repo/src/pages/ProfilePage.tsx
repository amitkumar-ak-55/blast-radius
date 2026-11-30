import { User } from "@/types";
import UserCard from "../components/UserCard";
import { UserService } from "../services/userService";

export async function loadProfile(user: User) {
  const svc = new UserService();
  await svc.save(user);
  return <UserCard user={user} />;
}
