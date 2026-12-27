/**
 * The identity epoch's own rules, without the shell around it.
 *
 * Which answers from the status endpoint count as "another identity", when a change
 * starts a new epoch and when it only notes who is signed in, and what an answered
 * login or logout does to the bookkeeping. What the epoch is for — kept-alive pages
 * that must not outlive the account that loaded them — is `components/IdentityEpoch.spec.ts`.
 */
import { mount } from '@vue/test-utils'
import { defineComponent, ref, type Ref } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { AuthStatus } from '@/api/client'
import { identityKey, onIdentityChange, sessionChanged, useIdentityEpoch } from './identity'

const signedIn = (subject: string, role = 'owner'): AuthStatus => ({
  mode: 'token',
  subject,
  role,
  expires_at: 0,
  loopback: false,
  login_available: false,
  init_token_generated: false,
  bootstrap_state: 'redeemed',
  bootstrap_path: '',
  ttl_seconds: 0,
})

const signedOut = (): AuthStatus => ({ ...signedIn(''), mode: 'none', role: 'anonymous' })

describe('identityKey', () => {
  it('names the account and the role its token carries', () => {
    expect(identityKey(signedIn('alice'))).toBe(identityKey({ ...signedIn('alice') }))
    expect(identityKey(signedIn('alice'))).not.toBe(identityKey(signedIn('bob')))
    expect(identityKey(signedIn('alice'))).not.toBe(identityKey(signedIn('alice', 'member')))
  })

  it('loopback is one identity per role; no session and a dead token are nobody', () => {
    expect(identityKey({ ...signedOut(), mode: 'loopback', role: 'admin' })).toBe('loopback:admin')
    expect(identityKey(null)).toBe('')
    expect(identityKey(signedOut())).toBe('')
    expect(identityKey({ ...signedOut(), mode: 'invalid' })).toBe('')
  })
})

describe('useIdentityEpoch', () => {
  const shells: { unmount: () => void }[] = []

  /** A mounted component holding the epoch, on a `status` the test sets by hand. */
  function bind(initial: AuthStatus | null) {
    const status = ref<AuthStatus | null>(initial)
    let epoch!: Ref<number>
    const wrapper = mount(
      defineComponent({
        setup() {
          epoch = useIdentityEpoch(status)
          return () => null
        },
      }),
    )
    shells.push(wrapper)
    return { status, epoch }
  }

  afterEach(() => {
    for (const shell of shells.splice(0)) shell.unmount()
  })

  it('the first answer only binds: the opening page already carries that session', () => {
    const { status, epoch } = bind(null)
    const before = epoch.value

    status.value = signedIn('alice')

    expect(epoch.value).toBe(before)
  })

  it('a re-read of the same identity starts nothing, another account does', () => {
    const { status, epoch } = bind(signedIn('alice'))
    const before = epoch.value

    status.value = { ...signedIn('alice') }
    expect(epoch.value).toBe(before)

    // Observed in the same tick: the page tree is re-keyed before its next frame.
    status.value = signedIn('bob')
    expect(epoch.value).toBe(before + 1)
  })

  it('a new role is a new identity', () => {
    const { status, epoch } = bind(signedIn('alice'))
    const before = epoch.value

    status.value = signedIn('alice', 'member')
    expect(epoch.value).toBe(before + 1)
  })

  it('signing out starts an epoch, and so does signing back in as the same account', () => {
    const { status, epoch } = bind(signedIn('alice'))
    const before = epoch.value

    status.value = signedOut()
    expect(epoch.value).toBe(before + 1)

    status.value = signedIn('alice')
    expect(epoch.value).toBe(before + 2)
  })

  it('an answered login or logout starts an epoch at once; the status that follows only rebinds', () => {
    const { status, epoch } = bind(signedIn('alice'))
    const before = epoch.value
    const hook = vi.fn()
    const off = onIdentityChange(hook)

    try {
      sessionChanged()
      expect(epoch.value).toBe(before + 1)
      expect(hook).toHaveBeenCalledTimes(1)

      // The store reads the session after the answer: that is the same new identity.
      status.value = signedIn('bob')
      expect(epoch.value).toBe(before + 1)
      expect(hook).toHaveBeenCalledTimes(1)

      status.value = signedIn('carol')
      expect(epoch.value).toBe(before + 2)
      expect(hook).toHaveBeenCalledTimes(2)
    } finally {
      off()
    }

    sessionChanged()
    expect(hook).toHaveBeenCalledTimes(2)
  })

  it('a status that was already there when the shell mounted counts as bound', () => {
    const { status, epoch } = bind(signedIn('alice'))
    const before = epoch.value

    status.value = signedIn('bob')
    expect(epoch.value).toBe(before + 1)
  })

  it('after an answered sign-in as the same account, a later sign-out still starts an epoch', () => {
    const { status, epoch } = bind(signedIn('alice'))

    sessionChanged()
    const afterLogin = epoch.value

    // The read that follows names the same account. The epoch was already started
    // above, so this only re-binds — it must not leave the shell unbound, or the
    // sign-out below would be swallowed as "never bound yet" and its pages kept.
    status.value = signedIn('alice')
    expect(epoch.value).toBe(afterLogin)

    status.value = signedOut()
    expect(epoch.value).toBe(afterLogin + 1)
  })

  it('a re-bind mark whose read never landed does not swallow the next real change', () => {
    vi.useFakeTimers()
    try {
      const { status, epoch } = bind(signedIn('alice'))
      sessionChanged()
      const afterAnswer = epoch.value

      // No status read lands after the answer; the pending mark must expire.
      vi.advanceTimersByTime(1_100)
      status.value = signedIn('bob')
      expect(epoch.value).toBe(afterAnswer + 1)
    } finally {
      vi.useRealTimers()
    }
  })
})
