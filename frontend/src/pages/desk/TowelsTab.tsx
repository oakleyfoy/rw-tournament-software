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
import { TowelColorPill } from './towelColor'

type StatusFilter = 'all' | 'missing'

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

  const applyInventory = (next: TowelInventoryResponse) => {
    setInventory(next)
    onCorrected?.()
  }

  return (
    <div style={{ display: 'grid', gap: 8 }}>
      {summary.missing > 0 && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, background: '#d32f2f', color: '#fff', borderRadius: 6, padding: '8px 12px' }}>
          <div style={{ fontSize: 28, fontWeight: 800, lineHeight: 1 }}>{summary.missing}</div>
          <div style={{ fontWeight: 800, fontSize: 14 }}>Missing Towel Assignments</div>
        </div>
      )}
      {showSyncWarning && (
        <div style={{ border: '1px solid #ef9a9a', background: '#fff5f5', borderRadius: 6, padding: '8px 10px', fontSize: 12, color: '#8e2424' }}>
          <div style={{ fontWeight: 800 }}>
            {inventory.sync.message || 'Towel counts need review.'}
          </div>
          {!inventory.reconciled && inventory.discrepancies.filter((item) => !item.name).map((item) => (
            <div key={item.reason}>{item.reason}</div>
          ))}
        </div>
      )}

      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        <SummaryTile label="Unique players" value={summary.uniquePlayers} />
        <SummaryTile label="Towels assigned" value={summary.assigned} />
        <SummaryTile label="Missing assignments" value={summary.missing} alert={summary.missing > 0} />
        <SummaryTile label="Colors used" value={summary.colorsUsed} />
      </div>

      {missingPlayers.length > 0 ? (
        <ExceptionTable
          players={missingPlayers}
          rwosPlayers={inventory.rwosPlayers || []}
          tournamentId={tournamentId}
          versionId={versionId}
          onInventory={applyInventory}
        />
      ) : countsReconcile ? (
        <div style={{ border: '1px solid #a5d6a7', background: '#e8f5e9', color: '#1b5e20', borderRadius: 6, padding: '8px 10px', fontWeight: 800, fontSize: 13 }}>
          All Players Have Assigned Towels
        </div>
      ) : null}

      {conflicts.length > 0 && (
        <div style={{ border: '1px solid #ffcc80', background: '#fff8e1', borderRadius: 6, padding: '8px 10px', fontSize: 12, color: '#e65100' }}>
          <div style={{ fontWeight: 800 }}>Conflicting assignments to review</div>
          {conflicts.map((item) => (
            <div key={`${item.name}-${item.reason}`}>{item.name}: {item.reason}</div>
          ))}
        </div>
      )}

      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
        {inventory.colors.length === 0 ? (
          <span style={{ fontSize: 12, color: '#78909c' }}>No towel colors assigned.</span>
        ) : inventory.colors.map((color) => (
          <span key={color.color} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '3px 8px', border: '1px solid #e2e8f0', borderRadius: 999, background: '#fff', fontSize: 12 }}>
            <TowelColorPill colorName={color.color} labelMode="egg" />
            <span style={{ fontWeight: 700 }}>{color.color}</span>
            <span style={{ color: '#455a64' }}>{color.count}</span>
          </span>
        ))}
      </div>

      <div style={{ overflow: 'auto', border: '1px solid #dfe4ea', borderRadius: 6, background: '#fff' }}>
        <table style={{ borderCollapse: 'collapse', width: '100%', fontSize: 12 }}>
          <thead>
            <tr style={{ background: '#f8fafc' }}>
              <th style={headCell}>Color</th>
              {inventory.slots.map((slot) => (
                <th key={slot.key} style={headCell}>{slot.label}</th>
              ))}
              <th style={headCell}>Total</th>
            </tr>
          </thead>
          <tbody>
            {inventory.matrix.map((row) => (
              <tr key={row.color}>
                <td style={bodyCell}>
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <TowelColorPill colorName={row.color} labelMode="egg" />
                    {row.color}
                  </span>
                </td>
                {inventory.slots.map((slot) => (
                  <td key={slot.key} style={{ ...bodyCell, textAlign: 'right' }}>{row.counts[slot.key] || 0}</td>
                ))}
                <td style={{ ...bodyCell, textAlign: 'right', fontWeight: 800 }}>{row.total}</td>
              </tr>
            ))}
            <tr>
              <td style={{ ...bodyCell, fontWeight: 800 }}>Total</td>
              {inventory.slots.map((slot) => (
                <td key={slot.key} style={{ ...bodyCell, textAlign: 'right', fontWeight: 800 }}>{slot.total}</td>
              ))}
              <td style={{ ...bodyCell, textAlign: 'right', fontWeight: 800 }}>{summary.assigned}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
        <input
          type="search"
          value={nameQuery}
          onChange={(event) => setNameQuery(event.target.value)}
          placeholder="Find a player"
          style={filterInput}
        />
        <select value={slotFilter} onChange={(event) => setSlotFilter(event.target.value)} style={filterInput}>
          <option value="all">All time slots</option>
          {inventory.slots.map((slot) => (
            <option key={slot.key} value={slot.key}>{slot.label}</option>
          ))}
        </select>
        <select value={colorFilter} onChange={(event) => setColorFilter(event.target.value)} style={filterInput}>
          <option value="all">All colors</option>
          <option value="missing">Missing assignment</option>
          {inventory.colors.map((color) => (
            <option key={color.color} value={color.color}>{color.color}</option>
          ))}
        </select>
        <button type="button" onClick={() => setStatusFilter(statusFilter === 'missing' ? 'all' : 'missing')} style={filterButton(statusFilter === 'missing')}>
          Missing only
        </button>
        <span style={{ fontSize: 12, color: '#607d8b' }}>{filtered.length} shown</span>
      </div>

      <div style={{ overflow: 'auto', maxHeight: 420, border: '1px solid #dfe4ea', borderRadius: 6, background: '#fff' }}>
        <table style={{ borderCollapse: 'collapse', width: '100%', fontSize: 12 }}>
          <thead>
            <tr style={{ background: '#f8fafc', position: 'sticky', top: 0 }}>
              <th style={headCell}>Player</th>
              <th style={headCell}>Towel</th>
              <th style={headCell}>First match</th>
              <th style={headCell}>Report</th>
            </tr>
          </thead>
          <tbody>
            {filtered.map((player) => (
              <tr key={player.identity} style={{ background: player.status === 'assigned' ? '#fff' : '#ffebee' }}>
                <td style={bodyCell}>{player.name}</td>
                <td style={bodyCell}>
                  {player.status === 'assigned' && player.towelColor ? (
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                      <TowelColorPill colorName={player.towelColor} reportUrl={player.reportUrl} labelMode="egg" />
                      {player.towelColor}
                      {player.conflict ? <span style={{ color: '#e65100', fontWeight: 700 }}>Review</span> : null}
                    </span>
                  ) : (
                    <span style={{ color: '#b71c1c', fontWeight: 800 }}>
                      {player.status === 'ambiguous' ? 'Ambiguous' : 'Missing'}
                    </span>
                  )}
                </td>
                <td style={bodyCell}>{player.firstMatchLabel}</td>
                <td style={bodyCell}>
                  {player.reportUrl ? (
                    <a href={player.reportUrl} target="_blank" rel="noreferrer">Report</a>
                  ) : (
                    <span style={{ color: '#90a4ae' }}>—</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <details open={advancedOpen} onToggle={(event) => setAdvancedOpen((event.target as HTMLDetailsElement).open)}>
        <summary style={{ cursor: 'pointer', fontSize: 12, fontWeight: 700, color: '#455a64' }}>Advanced corrections</summary>
        <div style={{ marginTop: 8, fontSize: 12, color: '#546e7a' }}>
          Paste tab-separated Player Name, Towel Color, and optional Report URL. Only an exact full name from the Teams list is updated. A first name is rejected.
        </div>
        <textarea
          value={importText}
          onChange={(event) => setImportText(event.target.value)}
          placeholder={'Player Name\tTowel Color\tReport URL'}
          style={{ width: '100%', minHeight: 72, marginTop: 6, fontSize: 12, boxSizing: 'border-box' }}
        />
        <div style={{ display: 'flex', gap: 8, alignItems: 'center', marginTop: 6 }}>
          <button type="button" onClick={() => { void importRows() }} disabled={importing} style={filterButton(true)}>
            {importing ? 'Updating…' : 'Update matching players'}
          </button>
          {importMessage && <span>{importMessage}</span>}
        </div>
      </details>
    </div>
  )
}

function SummaryTile({ label, value, alert = false }: { label: string; value: number; alert?: boolean }) {
  return (
    <div style={{ minWidth: 120, padding: '6px 10px', borderRadius: 6, border: `1px solid ${alert ? '#ef9a9a' : '#e2e8f0'}`, background: alert ? '#ffebee' : '#fff' }}>
      <div style={{ fontSize: 10, fontWeight: 700, letterSpacing: 0.3, textTransform: 'uppercase', color: alert ? '#b71c1c' : '#607d8b' }}>{label}</div>
      <div style={{ fontSize: 20, fontWeight: 800, color: alert ? '#b71c1c' : '#1e293b', lineHeight: 1.2 }}>{value}</div>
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
    <div style={{ border: '1px solid #ef9a9a', background: '#fff', borderRadius: 6 }}>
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
