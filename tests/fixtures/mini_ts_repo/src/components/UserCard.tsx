import { User } from "@/types";
import { formatEmail, slugify } from "@/utils";

export interface UserCardProps {
  user: User;
}

/** Render a formatted profile card for a User. */
export default function UserCard({ user }: UserCardProps) {
  const email = formatEmail(user.email);
  const handle = slugify(user.id);
  return (
    <div data-id={handle}>
      <span>{email}</span>
    </div>
  );
}
