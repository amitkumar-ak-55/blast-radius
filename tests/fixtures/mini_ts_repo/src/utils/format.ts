/** Normalize an email address for display and storage. */
export function formatEmail(raw: string): string {
  return raw.trim().toLowerCase();
}
