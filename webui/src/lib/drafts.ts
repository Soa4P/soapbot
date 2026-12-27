/** Prefix of every draft key in localStorage. */
export const DRAFT_PREFIX = 'soapbot.draft.'

/**
 * Bumped by every `clearAllDrafts()`. A save that started before a sign-out (an
 * in-flight tail read deciding whether a failed send needs its draft) compares the
 * value captured before its await against this one: a mismatch means the sign-out
 * happened while it was deciding, and writing plaintext back after that would undo
 * the clear for the next user of this browser profile.
 */
let draftsEpoch = 0

export function draftsEpochNow(): number {
  return draftsEpoch
}

/**
 * Drop every stored draft.
 *
 * Drafts are plaintext and keyed by account and session, then read back by whichever
 * account opens the same browser profile. Signing out has to remove all of them, from
 * whichever surface did the signing out — the chat page's own button used to be the
 * only place that did, so a sign-out from the panel header (or a revoked session)
 * left the text behind.
 */
export function clearAllDrafts(): void {
  draftsEpoch += 1
  try {
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(DRAFT_PREFIX)) localStorage.removeItem(key)
    }
  } catch {
    // degraded: storage 被禁时没有草稿可清，也不该让登出失败。
  }
}
