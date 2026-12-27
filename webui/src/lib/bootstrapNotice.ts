import { ref } from 'vue'

/**
 * The single-use bootstrap credential returned by "revoke all tokens".
 *
 * It lives at module scope, not in a view: answering revoke-all clears the session
 * cookie, and every kept-alive page — SecurityView included — is unmounted by the
 * identity epoch before the caller receives the response. A component-local ref was
 * therefore gone before it could be shown, defeating the one place the operator can
 * read the only way back in. Cleared when a session is established again.
 */
export const revokedBootstrap = ref('')

export function rememberRevokedBootstrap(token: string): void {
  revokedBootstrap.value = token
}

export function forgetRevokedBootstrap(): void {
  revokedBootstrap.value = ''
}
