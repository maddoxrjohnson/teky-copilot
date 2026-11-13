/** What Teky reads Gmail for. Job alerts only count when they're turned on. */
export function gmailReads(alertEmails: boolean | null | undefined) {
  return alertEmails
    ? "job alerts, confirmations and security codes"
    : "confirmations and security codes";
}

/** "reads job alerts and sends from your account" */
export function gmailUse(alertEmails: boolean | null | undefined) {
  return alertEmails
    ? "reads job alerts and sends from your account"
    : "reads confirmations and security codes, and sends from your account";
}
