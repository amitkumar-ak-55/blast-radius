import { User } from "@/types";
import { formatEmail } from "../utils";

export class BaseService {
  audit(tag: string): string {
    return tag.toUpperCase();
  }
}

/** Persistence service for user records. */
export class UserService extends BaseService {
  helper(email: string): string {
    return formatEmail(email);
  }

  async save(user: User): Promise<string> {
    this.audit("save");
    return this.helper(user.email);
  }
}
