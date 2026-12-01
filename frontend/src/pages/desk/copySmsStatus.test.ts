import { describe, expect, it } from 'vitest'
import { copySmsStatus, copySmsStatusColor } from './copySmsStatus'

describe('copy SMS dashboard status', () => {
  it('shows texts off when all texting is disabled', () => {
    expect(copySmsStatus(false, 'redirect')).toEqual({ label: 'Test Mode — Texts Off', tone: 'off' })
    expect(copySmsStatus(false, 'live').label).toBe('Test Mode — Texts Off')
  })

  it('shows texts redirected when texting and redirect are on', () => {
    expect(copySmsStatus(true, 'redirect')).toEqual({ label: 'Test Mode — Texts Redirected', tone: 'redirected' })
  })

  it('shows live texting in red when texting is on and redirect is off', () => {
    const live = copySmsStatus(true, 'live')
    const allowlist = copySmsStatus(true, 'allowlist')
    expect(live).toEqual({ label: 'Test Mode — Live Texting', tone: 'live' })
    expect(allowlist.label).toBe('Test Mode — Live Texting')
    expect(copySmsStatusColor(live.tone)).toBe('#b71c1c')
    expect(copySmsStatusColor('redirected')).not.toBe('#b71c1c')
  })
})
