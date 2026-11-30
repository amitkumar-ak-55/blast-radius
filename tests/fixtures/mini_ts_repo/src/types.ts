export type UserId = string;

/** Domain user record shared across services and UI components. */
export interface User {
  id: UserId;
  email: string;
}
