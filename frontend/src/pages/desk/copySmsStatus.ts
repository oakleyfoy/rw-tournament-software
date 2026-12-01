export type CopySmsTone = 'off' | 'redirected' | 'live'

export type CopySmsStatus = {
  label: string
  tone: CopySmsTone
}

export function copySmsStatus(textsEnabled: boolean, deliveryMode: string | null | undefined): CopySmsStatus {
  if (!textsEnabled) return { label: 'Test Mode — Texts Off', tone: 'off' }
  if ((deliveryMode || '').toLowerCase() === 'redirect') return { label: 'Test Mode — Texts Redirected', tone: 'redirected' }
  return { label: 'Test Mode — Live Texting', tone: 'live' }
}

export function copySmsStatusColor(tone: CopySmsTone): string {
  if (tone === 'live') return '#b71c1c'
  if (tone === 'redirected') return '#1565c0'
  return '#e65100'
}
