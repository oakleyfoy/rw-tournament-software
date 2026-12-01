import { useState } from 'react'
import { confirmSmsContact, type SmsReviewItem } from '../../api/client'

export function SmsReviewList({
  tournamentId,
  items,
  onResolved,
}: {
  tournamentId: number
  items: SmsReviewItem[] | undefined
  onResolved?: () => void
}) {
  const withheld = (items || []).filter((item) => item.status !== 'verified')
  const notes = (items || []).filter((item) => item.status === 'verified' && item.reason)
  if (withheld.length === 0 && notes.length === 0) return null
  return (
    <div style={{ marginTop: 8, padding: 8, border: '1px solid #ef9a9a', borderRadius: 6, background: '#ffebee' }}>
      {withheld.length > 0 && (
        <div style={{ fontSize: 13, fontWeight: 700, color: '#b71c1c', marginBottom: 6 }}>
          {withheld.length} player{withheld.length === 1 ? '' : 's'} will not receive this text
        </div>
      )}
      {withheld.map((item, index) => (
        <ReviewRow key={`${item.team_id}-${item.slot}-${index}`} tournamentId={tournamentId} item={item} onResolved={onResolved} />
      ))}
      {notes.map((item, index) => (
        <div key={`note-${index}`} style={{ fontSize: 12, color: '#6d4c41', marginTop: 4 }}>
          {item.player_name || item.team_name || 'Player'}: {item.reason}
        </div>
      ))}
    </div>
  )
}

function ReviewRow({
  tournamentId,
  item,
  onResolved,
}: {
  tournamentId: number
  item: SmsReviewItem
  onResolved?: () => void
}) {
  const [phone, setPhone] = useState('')
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState('')
  const canFix = Boolean(item.team_id && item.slot)
  const save = async () => {
    if (!item.team_id || !item.slot) return
    setSaving(true)
    setNotice('')
    try {
      await confirmSmsContact(tournamentId, { team_id: item.team_id, slot: item.slot, phone })
      setPhone('')
      setNotice('Contact saved. Preview again to include this player.')
      onResolved?.()
    } catch (error) {
      setNotice(error instanceof Error ? error.message : 'Could not save the contact')
    } finally {
      setSaving(false)
    }
  }
  return (
    <div style={{ padding: '6px 0', borderTop: '1px solid #ffcdd2', fontSize: 12 }}>
      <div style={{ fontWeight: 700 }}>{item.player_name || item.team_name || 'Player'}</div>
      <div style={{ color: '#b71c1c' }}>{item.reason}</div>
      {canFix && (
        <div style={{ display: 'flex', gap: 6, marginTop: 4 }}>
          <input
            aria-label={`Phone for ${item.player_name || 'player'}`}
            value={phone}
            onChange={(event) => setPhone(event.target.value)}
            placeholder="Correct phone"
            style={{ flex: 1, padding: 4, border: '1px solid #ef9a9a', borderRadius: 4 }}
          />
          <button type="button" disabled={saving || !phone.trim()} onClick={() => { void save() }} style={{ padding: '4px 8px', cursor: 'pointer' }}>
            {saving ? 'Saving…' : 'Save contact'}
          </button>
        </div>
      )}
      {notice && <div style={{ marginTop: 4 }}>{notice}</div>}
    </div>
  )
}
