import { useEffect, useMemo, useState, type CSSProperties } from 'react'
import {
  assignTowelException,
  getTowelInventory,
  importTemporaryPlayerLookups,
  matchTowelException,
  retryTowelExceptions,
  type TowelInventoryPlayer,
  type TowelInventoryResponse,
  type TowelRwOsPlayer,
} from '../../api/client'
import { getTowelPillStyles, TowelColorPill } from './towelColor'

type StatusFilter = 'all' | 'missing' | 'assigned'

export function TowelsTab({
  tournamentId,
  versionId,
  reloadKey,
  onCorrected,
}: {
  tournamentId: number
  versionId: number | null
  reloadKey: number
  onCorrected?: () => void
}) {
  const [inventory, setInventory] = useState<TowelInventoryResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [nameQuery, setNameQuery] = useState('')
  const [slotFilter, setSlotFilter] = useState('all')
  const [colorFilter, setColorFilter] = useState('all')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [nameSort, setNameSort] = useState<'asc' | 'desc'>('asc')
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [importText, setImportText] = useState('')
  const [importing, setImporting] = useState(false)
  const [importMessage, setImportMessage] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    setError(null)
    getTowelInventory(tournamentId, versionId)
      .then((response) => {
        if (!cancelled) setInventory(response)
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(reason instanceof Error ? reason.message : 'Failed to load towel inventory')
      })
    return () => {
      cancelled = true
    }
  }, [tournamentId, versionId, reloadKey])

  const players = inventory?.players || []
  const filtered = useMemo(() => {
    const needle = nameQuery.trim().toLowerCase()
    return players.filter((player) => {
      if (needle && !player.name.toLowerCase().includes(needle)) return false
      if (slotFilter !== 'all' && player.firstMatchKey !== slotFilter) return false
      if (colorFilter === 'missing') {
        if (player.status === 'assigned') return false
      } else if (colorFilter !== 'all' && player.towelColor !== colorFilter) return false
      if (statusFilter === 'missing' && player.status === 'assigned') return false
      if (statusFilter === 'assigned' && player.status !== 'assigned') return false
      return true
    })
  }, [players, nameQuery, slotFilter, colorFilter, statusFilter])

  const importRows = async () => {
    if (!importText.trim()) {
      setImportMessage('Paste towel rows first.')
      return
    }
    setImporting(true)
    setImportMessage(null)
    try {
      const response = await importTemporaryPlayerLookups(tournamentId, importText)
      const rejected = response.rejected_names || []
      setImportMessage(
        rejected.length
          ? `Updated ${response.imported_count}. Rejected because they are not on a team: ${rejected.join(', ')}.`
          : `Updated ${response.imported_count} player${response.imported_count === 1 ? '' : 's'} on the Teams list.`
      )
      const refreshed = await getTowelInventory(tournamentId, versionId)
      setInventory(refreshed)
    } catch (reason: unknown) {
      setImportMessage(reason instanceof Error ? reason.message : 'Import failed')
    } finally {
      setImporting(false)
    }
  }

  if (error) return <div style={{ color: '#c62828', fontSize: 13 }}>{error}</div>
  if (!inventory) return <div style={{ color: '#607d8b', fontSize: 13 }}>Loading towel inventory…</div>

  const summary = inventory.summary
  const missingPlayers = players.filter((player) => player.status !== 'assigned')
  const conflicts = inventory.discrepancies.filter((item) => item.name)
  const countsReconcile = inventory.reconciled && summary.missing === 0
  const showSyncWarning = !inventory.sync.ok || !inventory.reconciled
  const timedSlots = inventory.slots.filter((slot) => slot.key !== 'unscheduled')
  const slotDays = [...new Set(timedSlots.map((slot) => slot.key.split('|')[0]).filter(Boolean))]
  const singleDay = slotDays.length === 1 ? slotDays[0] : null

  const applyInventory = (next: TowelInventoryResponse) => {
    setInventory(next)
    onCorrected?.()
  }

  return (
    <div className="towels-dashboard">
      <style>{towelsCss}</style>
      {showSyncWarning && (
        <div className="towels-note towels-note-warn">
          <strong>{inventory.sync.message || 'Towel counts need review.'}</strong>
          {!inventory.reconciled && inventory.discrepancies.filter((item) => !item.name).map((item) => (
            <div key={item.reason}>{item.reason}</div>
          ))}
        </div>
      )}

      <div className="towels-summary">
        <SummaryTile icon="players" label="Players" value={summary.uniquePlayers} />
        <SummaryTile icon="towels" label="Towels Assigned" value={summary.assigned} />
        <SummaryTile icon="missing" label="Missing Assignments" value={summary.missing} alert={summary.missing > 0} />
        <SummaryTile icon="colors" label="Colors Used" value={summary.colorsUsed} />
        {summary.missing > 0 ? (
          <div className="towels-status towels-status-alert" role="status">
            <span className="towels-status-mark">!</span>
            <span>{summary.missing} Missing Towel Assignments</span>
          </div>
        ) : countsReconcile ? (
          <div className="towels-status towels-status-ok" role="status">
            <span className="towels-status-mark">✓</span>
            <span>All Players Have Assigned Towels</span>
          </div>
        ) : (
          <div className="towels-status towels-status-alert" role="status">
            <span className="towels-status-mark">!</span>
            <span>Towel counts need review</span>
          </div>
        )}
      </div>

      {missingPlayers.length > 0 && (
        <ExceptionTable
          players={missingPlayers}
          rwosPlayers={inventory.rwosPlayers || []}
          tournamentId={tournamentId}
          versionId={versionId}
          onInventory={applyInventory}
        />
      )}

      {conflicts.length > 0 && (
        <div className="towels-note towels-note-conflict">
          <strong>Conflicting assignments to review</strong>
          {conflicts.map((item) => (
            <div key={`${item.name}-${item.reason}`}>{item.name}: {item.reason}</div>
          ))}
        </div>
      )}

      <section className="towels-colors">
        <div className="towels-section-title">Overall Color Totals ({summary.assigned})</div>
        <div className="towels-color-row">
          {inventory.colors.length === 0 ? (
            <span className="towels-muted">No towel colors assigned.</span>
          ) : inventory.colors.map((color) => {
            const tone = getTowelPillStyles(color.color)
            const selected = colorFilter === color.color
            return (
              <button
                key={color.color}
                type="button"
                className={selected ? 'towels-color-tile is-selected' : 'towels-color-tile'}
                style={{ borderColor: tone.borderColor }}
                aria-pressed={selected}
                onClick={() => setColorFilter(selected ? 'all' : color.color)}
              >
                <TowelColorPill colorName={color.color} labelMode="egg" />
                <span>{color.color}</span>
                <strong>{color.count}</strong>
              </button>
            )
          })}
        </div>
      </section>

      <div className="towels-main">
        <section className="towels-panel">
          <div className="towels-panel-head">
            <h2>Color Totals by First Match Time</h2>
            {singleDay && <div className="towels-date">{formatDay(singleDay)}</div>}
          </div>
          <div className="towels-slot-scroll">
            <table className="towels-table">
              <thead>
                <tr>
                  <th>Color</th>
                  {inventory.slots.map((slot) => (
                    <th key={slot.key} className="num">{singleDay ? slotTime(slot.key, slot.label) : slot.label}</th>
                  ))}
                  <th className="num total">Total</th>
                </tr>
              </thead>
              <tbody>
                {inventory.matrix.map((row, index) => (
                  <tr key={row.color} className={index % 2 === 1 ? 'alt' : undefined}>
                    <td>
                      <span className="towels-color-name">
                        <TowelColorPill colorName={row.color} labelMode="egg" />
                        {row.color}
                      </span>
                    </td>
                    {inventory.slots.map((slot) => (
                      <td key={slot.key} className="num">{row.counts[slot.key] || 0}</td>
                    ))}
                    <td className="num total">{row.total}</td>
                  </tr>
                ))}
                <tr className="totals">
                  <td>Total</td>
                  {inventory.slots.map((slot) => (
                    <td key={slot.key} className="num">{slot.total}</td>
                  ))}
                  <td className="num">{summary.assigned}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <section className="towels-panel">
          <div className="towels-panel-head towels-player-head">
            <h2>Player Towel List ({summary.uniquePlayers})</h2>
            <div className="towels-toolbar">
              <input
                type="search"
                value={nameQuery}
                onChange={(event) => setNameQuery(event.target.value)}
                placeholder="Search player..."
                aria-label="Search player"
              />
              <select value={slotFilter} onChange={(event) => setSlotFilter(event.target.value)} aria-label="Time slot">
                <option value="all">All Time Slots</option>
                {inventory.slots.map((slot) => (
                  <option key={slot.key} value={slot.key}>{singleDay ? slotTime(slot.key, slot.label) : slot.label}</option>
                ))}
              </select>
              <select value={colorFilter} onChange={(event) => setColorFilter(event.target.value)} aria-label="Towel color">
                <option value="all">All Colors</option>
                <option value="missing">Missing assignment</option>
                {inventory.colors.map((color) => (
                  <option key={color.color} value={color.color}>{color.color}</option>
                ))}
              </select>
              <select value={statusFilter} onChange={(event) => setStatusFilter(event.target.value as StatusFilter)} aria-label="Assignment status">
                <option value="all">All Players</option>
                <option value="assigned">Assigned</option>
                <option value="missing">Missing only</option>
              </select>
              {filtered.length !== players.length && <span className="towels-muted">{filtered.length} shown</span>}
            </div>
          </div>
          <div className="towels-player-scroll">
            <table className="towels-table towels-players">
              <thead>
                <tr>
                  <th>
                    <button type="button" className="towels-sort" onClick={() => setNameSort(nameSort === 'asc' ? 'desc' : 'asc')}>
                      Player {nameSort === 'asc' ? '↑' : '↓'}
                    </button>
                  </th>
                  <th>Towel</th>
                  <th>First Match</th>
                  <th>Report</th>
                </tr>
              </thead>
              <tbody>
                {[...filtered].sort((left, right) => left.name.localeCompare(right.name) * (nameSort === 'asc' ? 1 : -1)).map((player, index) => (
                  <tr key={player.identity} className={player.status === 'assigned' ? (index % 2 === 1 ? 'alt' : undefined) : 'missing'}>
                    <td>{player.name}</td>
                    <td>
                      {player.status === 'assigned' && player.towelColor ? (
                        <span className="towels-color-name">
                          <TowelColorPill colorName={player.towelColor} reportUrl={player.reportUrl} labelMode="egg" />
                          {player.towelColor}
                          {player.conflict ? <span className="towels-review">Review</span> : null}
                        </span>
                      ) : (
                        <span className="towels-missing-label">{player.status === 'ambiguous' ? 'Ambiguous' : 'Missing'}</span>
                      )}
                    </td>
                    <td>{formatPlayerMatch(player)}</td>
                    <td>
                      {player.reportUrl ? (
                        <a href={player.reportUrl} target="_blank" rel="noreferrer">Report</a>
                      ) : (
                        <span className="towels-muted">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </div>

      <details className="towels-advanced" open={advancedOpen} onToggle={(event) => setAdvancedOpen((event.target as HTMLDetailsElement).open)}>
        <summary>Advanced corrections</summary>
        <div className="towels-muted">
          Paste tab-separated Player Name, Towel Color, and optional Report URL. Only an exact full name from the Teams list is updated. A first name is rejected.
        </div>
        <textarea
          value={importText}
          onChange={(event) => setImportText(event.target.value)}
          placeholder={'Player Name\tTowel Color\tReport URL'}
        />
        <div className="towels-advanced-actions">
          <button type="button" onClick={() => { void importRows() }} disabled={importing}>
            {importing ? 'Updating…' : 'Update matching players'}
          </button>
          {importMessage && <span>{importMessage}</span>}
        </div>
      </details>
    </div>
  )
}

function SummaryTile({
  icon,
  label,
  value,
  alert = false,
}: {
  icon: 'players' | 'towels' | 'missing' | 'colors'
  label: string
  value: number
  alert?: boolean
}) {
  return (
    <div className={alert ? 'towels-card is-alert' : 'towels-card'}>
      <SummaryIcon name={icon} alert={alert} />
      <div>
        <div className="towels-card-label">{label}</div>
        <div className="towels-card-value">{value}</div>
      </div>
    </div>
  )
}

function ExceptionTable({
  players,
  rwosPlayers,
  tournamentId,
  versionId,
  onInventory,
}: {
  players: TowelInventoryPlayer[]
  rwosPlayers: TowelRwOsPlayer[]
  tournamentId: number
  versionId: number | null
  onInventory: (inventory: TowelInventoryResponse) => void
}) {
  const [busy, setBusy] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [colors, setColors] = useState<Record<string, string>>({})
  const [queries, setQueries] = useState<Record<string, string>>({})
  const [selectedRw, setSelectedRw] = useState<Record<string, string>>({})

  const run = async (key: string, action: () => Promise<TowelInventoryResponse>) => {
    setBusy(key)
    setActionError(null)
    try {
      const next = await action()
      onInventory(next)
      if (!next.sync.ok && next.sync.message) setActionError(next.sync.message)
    } catch (reason: unknown) {
      setActionError(reason instanceof Error ? reason.message : 'Towel correction failed')
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="towels-exception">
      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, alignItems: 'center', padding: '8px 10px', background: '#ffebee' }}>
        <div>
          <div style={{ fontWeight: 800, color: '#b71c1c', fontSize: 13 }}>Missing towel assignments</div>
          <div style={{ fontSize: 12, color: '#8e2424' }}>These players stay on the roster. Assign a color or match the RW-OS record.</div>
        </div>
        <button
          type="button"
          disabled={busy !== null}
          onClick={() => { void run('all', () => retryTowelExceptions(tournamentId, versionId)) }}
          style={filterButton(true)}
        >
          {busy === 'all' ? 'Retrying…' : 'Retry All Missing Assignments'}
        </button>
      </div>
      {actionError && <div style={{ padding: '6px 10px', color: '#b71c1c', fontSize: 12 }}>{actionError}</div>}
      <div style={{ overflow: 'auto' }}>
        <table style={{ borderCollapse: 'collapse', width: '100%', fontSize: 12 }}>
          <thead>
            <tr style={{ background: '#fff' }}>
              <th style={headCell}>Player</th>
              <th style={headCell}>Partner</th>
              <th style={headCell}>Division</th>
              <th style={headCell}>First match</th>
              <th style={headCell}>Reason</th>
              <th style={headCell}>Correction</th>
            </tr>
          </thead>
          <tbody>
            {players.map((player) => {
              const query = (queries[player.identity] || '').trim().toLowerCase()
              const choices = rwosPlayers.filter((candidate) => {
                if (!query) return true
                return `${candidate.name} ${candidate.towelColor || ''}`.toLowerCase().includes(query)
              }).slice(0, 12)
              return (
                <tr key={player.identity} style={{ background: '#ffebee' }}>
                  <td style={bodyCell}>{player.name}</td>
                  <td style={bodyCell}>{player.partner || '—'}</td>
                  <td style={bodyCell}>{player.division || '—'}</td>
                  <td style={bodyCell}>{player.firstMatchLabel}</td>
                  <td style={{ ...bodyCell, color: '#b71c1c', fontWeight: 700, whiteSpace: 'normal', minWidth: 180 }}>{player.reason || 'No towel color is assigned.'}</td>
                  <td style={bodyCell}>
                    <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
                      <button
                        type="button"
                        disabled={busy !== null}
                        onClick={() => { void run(player.identity, () => retryTowelExceptions(tournamentId, versionId, player.identity)) }}
                        style={filterButton(false)}
                      >
                        {busy === player.identity ? 'Retrying…' : 'Retry RW-OS Match'}
                      </button>
                      <input
                        value={queries[player.identity] || ''}
                        onChange={(event) => setQueries((current) => ({ ...current, [player.identity]: event.target.value }))}
                        placeholder="Find RW-OS player"
                        style={{ ...filterInput, width: 140 }}
                      />
                      <select
                        value={selectedRw[player.identity] || ''}
                        onChange={(event) => setSelectedRw((current) => ({ ...current, [player.identity]: event.target.value }))}
                        style={filterInput}
                      >
                        <option value="">RW-OS record</option>
                        {choices.map((candidate) => (
                          <option key={candidate.rwId} value={candidate.rwId}>
                            {candidate.name}{candidate.towelColor ? ` · ${candidate.towelColor}` : ' · no color'}
                          </option>
                        ))}
                      </select>
                      <button
                        type="button"
                        disabled={busy !== null || !selectedRw[player.identity]}
                        onClick={() => { void run(`match-${player.identity}`, () => matchTowelException(tournamentId, player.identity, selectedRw[player.identity], versionId)) }}
                        style={filterButton(false)}
                      >
                        Match
                      </button>
                      <input
                        value={colors[player.identity] || ''}
                        onChange={(event) => setColors((current) => ({ ...current, [player.identity]: event.target.value }))}
                        placeholder="Towel color"
                        style={{ ...filterInput, width: 110 }}
                      />
                      <button
                        type="button"
                        disabled={busy !== null || !(colors[player.identity] || '').trim()}
                        onClick={() => { void run(`color-${player.identity}`, () => assignTowelException(tournamentId, player.identity, colors[player.identity], versionId)) }}
                        style={filterButton(true)}
                      >
                        Assign color
                      </button>
                    </div>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

const headCell: CSSProperties = {
  textAlign: 'left',
  padding: '6px 8px',
  borderBottom: '1px solid #e2e8f0',
  whiteSpace: 'nowrap',
  fontSize: 11,
  color: '#455a64',
}

const bodyCell: CSSProperties = {
  padding: '5px 8px',
  borderBottom: '1px solid #f1f5f9',
  whiteSpace: 'nowrap',
}

const filterInput: CSSProperties = {
  padding: '5px 8px',
  border: '1px solid #cbd5e1',
  borderRadius: 4,
  fontSize: 12,
}

function filterButton(active: boolean): CSSProperties {
  return {
    padding: '5px 8px',
    borderRadius: 4,
    border: '1px solid #cbd5e1',
    background: active ? '#e8eaf6' : '#fff',
    fontSize: 12,
    fontWeight: 700,
    cursor: 'pointer',
  }
}

function formatClock(value: string): string {
  const [hourText, minuteText] = value.split(':')
  const hour = Number(hourText)
  const minute = Number(minuteText)
  if (!Number.isFinite(hour) || !Number.isFinite(minute)) return value
  const suffix = hour < 12 ? 'AM' : 'PM'
  const hour12 = hour % 12 || 12
  return `${hour12}:${String(minute).padStart(2, '0')} ${suffix}`
}

function formatDay(day: string): string {
  const date = new Date(`${day}T12:00:00`)
  if (Number.isNaN(date.getTime())) return day
  return date.toLocaleDateString('en-US', { weekday: 'long', month: 'long', day: 'numeric' })
}

function slotTime(key: string, label: string): string {
  if (key === 'unscheduled') return 'Unscheduled'
  const clock = key.split('|')[1]
  return clock ? formatClock(clock) : label
}

function formatPlayerMatch(player: TowelInventoryPlayer): string {
  if (player.firstMatchKey === 'unscheduled') return 'Unscheduled'
  const [day, clock] = player.firstMatchKey.split('|')
  if (!day || !clock) return player.firstMatchLabel
  const date = new Date(`${day}T12:00:00`)
  if (Number.isNaN(date.getTime())) return player.firstMatchLabel
  const shortDay = date.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' })
  return `${shortDay} – ${formatClock(clock)}`
}

function SummaryIcon({ name, alert }: { name: 'players' | 'towels' | 'missing' | 'colors'; alert: boolean }) {
  const color = alert ? '#d32f2f' : '#1a237e'
  if (name === 'missing') return <span className="towels-icon towels-icon-alert" aria-hidden="true">!</span>
  if (name === 'players') {
    return (
      <svg className="towels-icon" viewBox="0 0 24 24" aria-hidden="true">
        <path fill={color} d="M12 12a4 4 0 1 0-4-4 4 4 0 0 0 4 4zm0 2c-3.3 0-8 1.7-8 5v1h16v-1c0-3.3-4.7-5-8-5z" />
      </svg>
    )
  }
  if (name === 'towels') {
    return (
      <svg className="towels-icon" viewBox="0 0 24 24" aria-hidden="true">
        <path fill={color} d="M4 7h16v3H4zm1 4h14v8H5zm3 2v4h2v-4zm4 0v4h2v-4z" />
      </svg>
    )
  }
  return (
    <svg className="towels-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path fill={color} d="M4 4h7v7H4zm9 0h7v7h-7zM4 13h7v7H4zm9 0h7v7h-7z" />
    </svg>
  )
}

const towelsCss = `
.towels-dashboard {
  margin: -16px -24px;
  padding: 12px 16px 14px;
  background: #f4f7fb;
  height: calc(100vh - 150px);
  min-height: 520px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  box-sizing: border-box;
  min-width: 0;
  color: #1e293b;
}
.towels-summary {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr)) minmax(220px, 1.15fr);
  gap: 10px;
}
.towels-card, .towels-status {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  background: #fff;
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  padding: 10px 12px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
.towels-card.is-alert {
  background: #fff5f5;
  border-color: #f3b4b4;
}
.towels-card-label {
  font-size: 12px;
  font-weight: 700;
  color: #64748b;
}
.towels-card.is-alert .towels-card-label,
.towels-card.is-alert .towels-card-value { color: #c62828; }
.towels-card-value {
  font-size: 28px;
  font-weight: 800;
  line-height: 1.05;
  letter-spacing: -0.03em;
}
.towels-icon {
  width: 28px;
  height: 28px;
  flex: 0 0 auto;
}
.towels-icon-alert, .towels-status-mark {
  width: 28px;
  height: 28px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 800;
  flex: 0 0 auto;
}
.towels-icon-alert, .towels-status-alert .towels-status-mark {
  background: #d32f2f;
  color: #fff;
}
.towels-status { justify-content: center; font-weight: 800; font-size: 15px; text-align: center; }
.towels-status-ok { background: #e8f5e9; border-color: #a5d6a7; color: #1b5e20; }
.towels-status-ok .towels-status-mark { background: #2e7d32; color: #fff; width: 22px; height: 22px; font-size: 14px; }
.towels-status-alert { background: #ffebee; border-color: #ef9a9a; color: #b71c1c; }
.towels-colors, .towels-panel {
  background: #fff;
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
.towels-colors { padding: 8px 10px 10px; }
.towels-section-title, .towels-panel-head h2 {
  margin: 0;
  font-size: 14px;
  font-weight: 800;
}
.towels-color-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.towels-color-tile {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border-radius: 8px;
  border: 1px solid #cbd5e1;
  background: #fff;
  color: #1e293b;
  font-size: 13px;
  font-weight: 700;
  cursor: pointer;
}
.towels-color-tile strong { font-size: 14px; }
.towels-color-tile.is-selected { box-shadow: inset 0 0 0 1px currentColor; background: #f8fafc; }
.towels-main {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 45fr) minmax(0, 55fr);
  gap: 12px;
}
.towels-panel { min-width: 0; min-height: 0; display: flex; flex-direction: column; overflow: hidden; }
.towels-panel-head { padding: 10px 12px 8px; }
.towels-player-head { display: grid; gap: 8px; }
.towels-date { margin-top: 2px; font-size: 12px; font-weight: 700; color: #64748b; }
.towels-toolbar { display: grid; grid-template-columns: minmax(140px, 1.5fr) repeat(3, minmax(0, 1fr)); gap: 6px; align-items: center; }
.towels-toolbar input, .towels-toolbar select, .towels-advanced textarea {
  border: 1px solid #cbd5e1;
  border-radius: 6px;
  background: #fff;
  font-size: 12px;
  padding: 6px 8px;
  color: #1e293b;
  min-width: 0;
  width: 100%;
  box-sizing: border-box;
}
.towels-slot-scroll, .towels-player-scroll { min-height: 0; overflow: auto; }
.towels-player-scroll { flex: 1; }
.towels-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.towels-table th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: #1a237e;
  color: #fff;
  font-size: 12px;
  font-weight: 700;
  text-align: left;
  padding: 7px 8px;
  white-space: nowrap;
}
.towels-table td { padding: 5px 8px; border-bottom: 1px solid #eef2f6; white-space: nowrap; }
.towels-table .num { text-align: center; font-variant-numeric: tabular-nums; }
.towels-table .total, .towels-table tr.totals td { font-weight: 800; }
.towels-table tr.alt td { background: #f8fafc; }
.towels-table tr.totals td { background: #e8eefc; }
.towels-table tr.missing td { background: #ffebee; }
.towels-color-name { display: inline-flex; align-items: center; gap: 6px; }
.towels-sort {
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  font-weight: 700;
  cursor: pointer;
  padding: 0;
}
.towels-missing-label { color: #b71c1c; font-weight: 800; }
.towels-review { color: #e65100; font-weight: 800; }
.towels-muted { color: #78909c; font-size: 12px; }
.towels-note { border-radius: 8px; padding: 8px 10px; font-size: 12px; }
.towels-note-warn { border: 1px solid #ef9a9a; background: #fff5f5; color: #8e2424; }
.towels-note-conflict { border: 1px solid #ffcc80; background: #fff8e1; color: #e65100; }
.towels-exception {
  border: 1px solid #ef9a9a;
  background: #fff;
  border-radius: 10px;
  max-height: 220px;
  overflow: auto;
}
.towels-exception th {
  background: #1a237e;
  color: #fff;
  font-size: 12px;
}
.towels-advanced { font-size: 12px; color: #455a64; }
.towels-advanced summary { cursor: pointer; font-weight: 800; }
.towels-advanced textarea { width: 100%; min-height: 72px; margin-top: 6px; box-sizing: border-box; }
.towels-advanced-actions { display: flex; gap: 8px; align-items: center; margin-top: 6px; }
.towels-advanced-actions button {
  border: 1px solid #1a237e;
  background: #1a237e;
  color: #fff;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 700;
  padding: 6px 10px;
  cursor: pointer;
}
@media (max-width: 1100px) {
  .towels-dashboard { height: auto; min-height: 0; }
  .towels-summary { grid-template-columns: 1fr 1fr; }
  .towels-status { grid-column: 1 / -1; }
  .towels-main { grid-template-columns: 1fr; }
  .towels-player-scroll { max-height: 68vh; }
}
`
