import { createHmac } from "node:crypto";

export function signServerAuditToken(subject: string): string {
  const secret = process.env.JWT_SECRET ?? "dev-only-secret";
  return createHmac("sha256", secret).update(subject).digest("hex");
}
