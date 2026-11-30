import UserCard from "./UserCard";

export function testUserCardRender() {
  return <UserCard user={{ id: "1", email: "A@B.COM" }} />;
}
