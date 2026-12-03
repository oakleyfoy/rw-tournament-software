import { useRef, useState, type ReactNode } from 'react'
import { rebuildRwOsDraws, refreshRwOsImport, type RwOsDrawRebuildResult, type RwOsImportResponse } from '../../api/client'

type SnapshotTeam = {
  teamKey?: string
  displayName?: string
  display_name?: string
  fullName?: string
  full_name?: string
  drawLabel?: string
  draw_label?: string
  drawKind?: string
  player1?: { name?: string; towelColor?: string; towel_color?: string }
  player2?: { name?: string; towelColor?: string; towel_color?: string }
}

type FieldChange = {
  teamKey?: string
  teamLabel?: string
  drawLabel?: string
  playerName?: string
  field?: string
  before?: string | null
  after?: string | null
}

type OperationalDrift = {
  reconciliationNeeded?: boolean
  missingFromEvent?: string[]
  extraInEvent?: string[]
  missingFromDraw?: string[]
  extraInDraw?: string[]
}

type RefreshDiff = {
  changed?: boolean
  addedTeams?: SnapshotTeam[]
  withdrawnTeams?: SnapshotTeam[]
  partnerChanges?: Array<{ teamKey?: string }>
  drawChanges?: Array<{ teamKey?: string; before?: string | null; after?: string | null }>
  ratingChanges?: Array<{ teamKey?: string; before?: number | null; after?: number | null }>
  contactChanges?: FieldChange[]
  towelChanges?: FieldChange[]
  avoidGroupChanges?: FieldChange[]
  operationalDrift?: OperationalDrift
}

function sourceRosterUnchanged(diff: RefreshDiff | undefined): boolean {
  if (!diff) return false
  return !(
    (diff.addedTeams || []).length ||
    (diff.withdrawnTeams || []).length ||
    (diff.partnerChanges || []).length ||
    (diff.drawChanges || []).length ||
    (diff.ratingChanges || []).length ||
    (diff.contactChanges || []).length ||
    (diff.towelChanges || []).length ||
    (diff.avoidGroupChanges || []).length
  )
}

type RosterSummary = {
  synchronized?: boolean
  rwOsTeamCount?: number
  tournamentTeamCount?: number
  expectedEligiblePlayers?: number
  actualTournamentPlayers?: number
  towelRosterCount?: number
  assignedTowelColors?: number
  unassignedTowelColors?: number
  missingPlayers?: string[]
}

type RefreshResult = {
  diff: RefreshDiff
  applied: boolean
  rosterProjection?: RwOsImportResponse['rosterProjection']
  rosterSummary?: RosterSummary
}

type Notice = { code?: string; message?: string }

const STAFF_WARNING_CODES = new Set([
  'draw_slot_left_open',
  'roster_draw_placement_unresolved',
  'roster_reconciliation_blocked',
  'roster_reconciliation_incomplete',
  'team_would_move',
  'draw_protection',
  'live_draw_protection_blocks_structural_change',
])

function reconciliationIncomplete(result: RefreshResult | null): boolean {
  return (result?.rosterProjection?.conflicts || []).some((item) => item.code === 'roster_reconciliation_incomplete')
}

function teamLabel(team: SnapshotTeam): string {
  return team.displayName || team.display_name || team.fullName || team.full_name || team.teamKey || 'Team'
}

function drawLabel(team: SnapshotTeam): string {
  return team.drawLabel || team.draw_label || team.drawKind || 'Event'
}

function towelPair(team: SnapshotTeam): string {
  const first = team.player1?.towelColor || team.player1?.towel_color || '—'
  const second = team.player2?.towelColor || team.player2?.towel_color || '—'
  return `${first} / ${second}`
}

function showValue(value: string | null | undefined): string {
  return value == null || value === '' ? '—' : value
}

export function staffAttentionItems(result: RefreshResult | null): Notice[] {
  if (!result?.rosterProjection) return []
  const warnings = result.rosterProjection.warnings || []
  const conflicts = result.rosterProjection.conflicts || []
  return [...conflicts, ...warnings].filter((item) => STAFF_WARNING_CODES.has(item.code || ''))
}

function countLine(count: number, singular: string, plural: string): string {
  return `${count} ${count === 1 ? singular : plural}`
}

export function rosterSummaryLines(summary: RosterSummary | undefined): string[] {
  if (!summary) return []
  const missing = summary.missingPlayers || []
  return [
    `RW-OS teams: ${summary.rwOsTeamCount ?? 0}`,
    `Tournament teams: ${summary.tournamentTeamCount ?? 0}`,
    `Expected eligible players: ${summary.expectedEligiblePlayers ?? 0}`,
    `Tournament players: ${summary.actualTournamentPlayers ?? 0}`,
    `Towel roster: ${summary.towelRosterCount ?? 0}`,
    `Towel colors assigned: ${summary.assignedTowelColors ?? 0}`,
    `Towel colors unassigned: ${summary.unassignedTowelColors ?? 0}`,
    missing.length ? `Missing or unmatched: ${missing.join(', ')}` : 'Missing or unmatched: none',
  ]
}

export function appliedSummaryLines(result: RefreshResult | null): string[] {
  const projection = result?.rosterProjection
  if (!projection) return []
  const towelUpdates = (projection.created?.towelRows ?? 0) + (projection.updated?.towelRows ?? 0)
  const wkw = projection.whoKnowsWho
  const lines = [
    countLine(projection.created?.teams ?? 0, 'team added', 'teams added'),
    countLine(projection.reconciled?.withdrawnTeams ?? 0, 'team withdrawn', 'teams withdrawn'),
    countLine(projection.updated?.contactFields ?? 0, 'player/contact change', 'player/contact changes'),
    countLine(towelUpdates, 'towel update', 'towel updates'),
  ]
  if (wkw && typeof wkw.current === 'number') {
    lines.push(
      `Who Knows Who: ${wkw.current} current connection${wkw.current === 1 ? '' : 's'}` +
        (wkw.added || wkw.removed
          ? ` (${wkw.added ?? 0} added, ${wkw.removed ?? 0} removed)`
          : ''),
    )
  } else {
    lines.push(countLine(projection.created?.wkwEdges ?? 0, 'Who-Knows-Who update', 'Who-Knows-Who updates'))
  }
  lines.push(countLine(projection.reconciled?.drawSlotsReplaced ?? 0, 'draw position updated', 'draw positions updated'))
  const seedUpdates = projection.updated?.seeds ?? 0
  if (seedUpdates > 0) {
    lines.push(countLine(seedUpdates, 'seed/rank update', 'seed/rank updates'))
  }
  return lines
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section style={{ marginBottom: 16 }}>
      <h3 style={{ margin: '0 0 8px', fontSize: 13, letterSpacing: 0.4 }}>{title}</h3>
      {children}
    </section>
  )
}

function ChangeCard({ children }: { children: ReactNode }) {
  return (
    <div style={{ padding: '8px 10px', marginBottom: 8, background: '#f7f7f7', borderRadius: 6, fontSize: 14 }}>
      {children}
    </div>
  )
}

function PreviewBody({ diff }: { diff: RefreshDiff }) {
  const added = diff.addedTeams || []
  const withdrawn = diff.withdrawnTeams || []
  const contacts = (diff.contactChanges || []).filter((change) => change.field !== 'name' || change.before !== change.after)
  const towels = diff.towelChanges || []
  const avoid = diff.avoidGroupChanges || []
  const drift = diff.operationalDrift
  return (
    <div data-testid="rw-os-change-preview">
      {drift?.reconciliationNeeded && (
        <Section title="LOCAL ROSTER DRIFT">
          <ChangeCard>
            <div>Tournament Software event or draw membership does not match the current RW-OS roster.</div>
          </ChangeCard>
        </Section>
      )}
      {added.length > 0 && (
        <Section title="NEW TEAM">
          {added.map((team) => (
            <ChangeCard key={team.teamKey}>
              <div>{drawLabel(team)}</div>
              <strong>{teamLabel(team)}</strong>
              <div>Towels: {towelPair(team)}</div>
            </ChangeCard>
          ))}
        </Section>
      )}
      {withdrawn.length > 0 && (
        <Section title="WITHDRAWN / REMOVED">
          {withdrawn.map((team) => (
            <ChangeCard key={team.teamKey}>
              <div>{drawLabel(team)}</div>
              <strong>{teamLabel(team)}</strong>
            </ChangeCard>
          ))}
        </Section>
      )}
      {contacts.length > 0 && (
        <Section title="PLAYER / CONTACT CHANGES">
          {contacts.map((change, index) => (
            <ChangeCard key={`${change.teamKey}-${change.field}-${index}`}>
              <div>{change.drawLabel}</div>
              <strong>{change.playerName || change.teamLabel}</strong>
              <div>
                {change.field}: {showValue(change.before)} → {showValue(change.after)}
              </div>
            </ChangeCard>
          ))}
        </Section>
      )}
      {towels.length > 0 && (
        <Section title="TOWEL CHANGES">
          {towels.map((change, index) => (
            <ChangeCard key={`${change.teamKey}-towel-${index}`}>
              <div>{change.drawLabel}</div>
              <strong>{change.playerName}</strong>
              <div>
                {showValue(change.before)} → {showValue(change.after)}
              </div>
            </ChangeCard>
          ))}
        </Section>
      )}
      {avoid.length > 0 && (
        <Section title="WHO-KNOWS-WHO CHANGES">
          {avoid.map((change) => (
            <ChangeCard key={change.teamKey}>
              <div>{change.drawLabel}</div>
              <strong>{change.teamLabel}</strong>
              <div>
                Avoid Group {showValue(change.before)} → {showValue(change.after)}
              </div>
            </ChangeCard>
          ))}
        </Section>
      )}
      {(diff.partnerChanges || []).length > 0 && (
        <Section title="PARTNER CHANGES">
          {(diff.partnerChanges || []).map((change) => (
            <ChangeCard key={change.teamKey}>
              <strong>{change.teamKey}</strong>
            </ChangeCard>
          ))}
        </Section>
      )}
      {(diff.drawChanges || []).length > 0 && (
        <Section title="DRAW CHANGES">
          {(diff.drawChanges || []).map((change) => (
            <ChangeCard key={change.teamKey}>
              <strong>{change.teamKey}</strong>
              <div>
                {showValue(change.before)} → {showValue(change.after)}
              </div>
            </ChangeCard>
          ))}
        </Section>
      )}
      {(diff.ratingChanges || []).length > 0 && (
        <Section title="RATING CHANGES">
          {(diff.ratingChanges || []).map((change) => (
            <ChangeCard key={change.teamKey}>
              <strong>{change.teamKey}</strong>
              <div>
                {showValue(change.before == null ? null : String(change.before))} → {showValue(change.after == null ? null : String(change.after))}
              </div>
            </ChangeCard>
          ))}
        </Section>
      )}
    </div>
  )
}

export function DeskRwOsRefresh({
  importId,
  onApplied,
}: {
  importId: number | null
  onApplied: () => void | Promise<void>
}) {
  const [open, setOpen] = useState(false)
  const [phase, setPhase] = useState<'idle' | 'checking' | 'preview' | 'applying' | 'done'>('idle')
  const [preview, setPreview] = useState<RefreshResult | null>(null)
  const [applied, setApplied] = useState<RefreshResult | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [rebuildOpen, setRebuildOpen] = useState(false)
  const [rebuildPhase, setRebuildPhase] = useState<'confirm' | 'running' | 'done' | 'error'>('confirm')
  const [rebuildResult, setRebuildResult] = useState<RwOsDrawRebuildResult | null>(null)
  const [rebuildError, setRebuildError] = useState<string | null>(null)
  const busy = useRef(false)

  if (importId == null) return null

  const close = () => {
    if (phase === 'checking' || phase === 'applying') return
    setOpen(false)
    setPhase('idle')
    setPreview(null)
    setApplied(null)
    setError(null)
  }

  const check = async () => {
    if (busy.current) return
    busy.current = true
    setOpen(true)
    setPhase('checking')
    setError(null)
    setApplied(null)
    try {
      const result = (await refreshRwOsImport(importId, false)) as RefreshResult
      if (result.applied) {
        setApplied(result)
        setPhase('done')
        await onApplied()
      } else {
        setPreview(result)
        setPhase('preview')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not check RW-OS')
      setPhase('preview')
    } finally {
      busy.current = false
    }
  }

  const apply = async () => {
    if (busy.current) return
    busy.current = true
    setPhase('applying')
    setError(null)
    try {
      const result = (await refreshRwOsImport(importId, true)) as RefreshResult
      setApplied(result)
      setPhase('done')
      await onApplied()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not apply RW-OS changes')
      setPhase('preview')
    } finally {
      busy.current = false
    }
  }

  const attention = staffAttentionItems(applied)
  const current = preview?.diff?.changed === false
  const refreshBusy = phase === 'checking' || phase === 'applying' || rebuildPhase === 'running'

  const openRebuild = () => {
    if (busy.current || refreshBusy) return
    setRebuildResult(null)
    setRebuildError(null)
    setRebuildPhase('confirm')
    setRebuildOpen(true)
  }

  const closeRebuild = () => {
    if (rebuildPhase === 'running') return
    setRebuildOpen(false)
    setRebuildPhase('confirm')
    setRebuildResult(null)
    setRebuildError(null)
  }

  const confirmRebuild = async () => {
    if (busy.current) return
    busy.current = true
    setRebuildPhase('running')
    setRebuildError(null)
    try {
      const result = await rebuildRwOsDraws(importId)
      setRebuildResult(result)
      setRebuildPhase('done')
      await onApplied()
    } catch (err) {
      setRebuildError(err instanceof Error ? err.message : 'Could not rebuild draws')
      setRebuildPhase('error')
    } finally {
      busy.current = false
    }
  }

  return (
    <>
      <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start', flexWrap: 'wrap' }}>
        <div style={{ maxWidth: 240 }}>
          <button
            type="button"
            onClick={check}
            disabled={refreshBusy}
            style={{
              padding: '6px 14px',
              fontSize: 12,
              fontWeight: 700,
              backgroundColor: '#fff',
              color: '#1a237e',
              border: 'none',
              borderRadius: 4,
              cursor: refreshBusy ? 'default' : 'pointer',
            }}
          >
            {phase === 'checking' ? 'Checking RW-OS…' : phase === 'applying' ? 'Applying RW-OS Changes…' : 'Check RW-OS for Changes'}
          </button>
          <div style={{ fontSize: 11, lineHeight: 1.35, marginTop: 4, opacity: 0.9 }}>
            Copies RW-OS teams, partners, names, emails, cellphones, and ratings onto this tournament. Fills open TBD slots. Does not rebuild draws.
          </div>
        </div>
        <div style={{ maxWidth: 280 }}>
          <button
            type="button"
            onClick={openRebuild}
            disabled={refreshBusy}
            style={{
              padding: '6px 14px',
              fontSize: 12,
              fontWeight: 700,
              backgroundColor: '#fff',
              color: '#1a237e',
              border: 'none',
              borderRadius: 4,
              cursor: refreshBusy ? 'default' : 'pointer',
            }}
          >
            Refresh RW-OS + Rebuild Draws
          </button>
          <div style={{ fontSize: 11, lineHeight: 1.35, marginTop: 4, opacity: 0.9 }}>
            Updates current RW-OS data and creates fresh draws. Existing match numbers, dates, times, courts, and grid positions stay in place.
          </div>
        </div>
      </div>
      {open && (
        <div
          role="dialog"
          aria-label="RW-OS roster changes"
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0,0,0,0.45)',
            zIndex: 3000,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 24,
          }}
        >
          <div style={{ background: '#fff', color: '#222', borderRadius: 8, maxWidth: 640, width: '100%', maxHeight: '80vh', overflow: 'auto', padding: 20 }}>
            {phase === 'checking' && <p>Checking RW-OS…</p>}
            {error && <p style={{ color: '#b71c1c' }}>{error}</p>}
            {phase === 'preview' && current && preview?.rosterSummary?.synchronized === false && (
              <>
                <h2 style={{ marginTop: 0 }}>Roster Discrepancies Remain</h2>
                <p>
                  No new RW-OS download changes were found. Players who are on the roster but not in the draw will replace teams that are no longer in the draws.
                </p>
                <ul>
                  {rosterSummaryLines(preview.rosterSummary).map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
                <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
                  <button type="button" onClick={close}>Close</button>
                  <button type="button" onClick={apply}>Update the draw</button>
                </div>
              </>
            )}
            {phase === 'preview' && current && preview?.rosterSummary?.synchronized !== false && (
              <>
                <h2 style={{ marginTop: 0 }}>RW-OS Roster Is Current</h2>
                <p>No player or team changes were found.</p>
                {preview?.rosterSummary && (
                  <ul>
                    {rosterSummaryLines(preview.rosterSummary).map((line) => (
                      <li key={line}>{line}</li>
                    ))}
                  </ul>
                )}
                <button type="button" onClick={close}>Close</button>
              </>
            )}
            {phase === 'preview' && preview && !current && (
              <>
                <h2 style={{ marginTop: 0 }}>RW-OS Changes Found</h2>
                <p style={{ fontSize: 13, color: '#555' }}>
                  Nothing is changed until you apply. Apply uses the latest RW-OS roster, not this preview alone.
                </p>
                <PreviewBody diff={preview.diff} />
                <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
                  <button type="button" onClick={close}>Cancel</button>
                  <button type="button" onClick={apply}>Apply RW-OS Changes</button>
                </div>
              </>
            )}
            {phase === 'applying' && <p>Applying RW-OS Changes…</p>}
            {phase === 'done' && applied && (
              <>
                <h2 style={{ marginTop: 0 }}>
                  {reconciliationIncomplete(applied)
                    ? 'RW-OS Roster Was Not Reconciled'
                    : applied.rosterSummary?.synchronized === false
                      ? 'Roster Discrepancies Remain'
                    : sourceRosterUnchanged(applied.diff) && applied.diff.operationalDrift?.reconciliationNeeded
                      ? 'RW-OS Roster Reconciled'
                      : 'RW-OS Changes Applied'}
                </h2>
                {reconciliationIncomplete(applied) && (
                  <p>Tournament Software event or draw membership still does not match the current RW-OS roster.</p>
                )}
                {!reconciliationIncomplete(applied) &&
                  sourceRosterUnchanged(applied.diff) &&
                  applied.diff.operationalDrift?.reconciliationNeeded && (
                  <p>The RW-OS download had not changed. Tournament Software event and draw membership was reconciled to that roster.</p>
                )}
                <ul>
                  {appliedSummaryLines(applied).map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                  {rosterSummaryLines(applied.rosterSummary).map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
                <p>Tournament Desk has been refreshed.</p>
                {attention.length > 0 && (
                  <div data-testid="rw-os-staff-attention">
                    <h3>{attention.length} items need staff attention</h3>
                    <p>Needs Staff Attention</p>
                    {attention.map((item, index) => (
                      <p key={`${item.code}-${index}`} style={{ whiteSpace: 'pre-line' }}>{item.message}</p>
                    ))}
                  </div>
                )}
                <button type="button" onClick={close}>Close</button>
              </>
            )}
          </div>
        </div>
      )}
      {rebuildOpen && (
        <div
          role="dialog"
          aria-label="Rebuild all draws"
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0,0,0,0.45)',
            zIndex: 3100,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 24,
          }}
        >
          <div style={{ background: '#fff', color: '#222', borderRadius: 8, maxWidth: 560, width: '100%', padding: 20 }}>
            {rebuildPhase === 'confirm' && (
              <>
                <h2 style={{ marginTop: 0 }}>REBUILD ALL DRAWS?</h2>
                <p>
                  This will refresh the latest teams, ratings, seeds, and Who-Knows-Who information from RW-OS and completely regenerate the tournament draws.
                </p>
                <p>
                  Your existing match numbers, schedule grid, dates, times, and court assignments will remain in place.
                </p>
                <p>Team placement and matchups will change.</p>
                <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
                  <button type="button" onClick={closeRebuild}>Cancel</button>
                  <button
                    type="button"
                    onClick={confirmRebuild}
                    style={{ background: '#c62828', color: '#fff', fontWeight: 700, border: 'none', borderRadius: 4, padding: '8px 12px' }}
                  >
                    Refresh & Rebuild Draws
                  </button>
                </div>
              </>
            )}
            {rebuildPhase === 'running' && <p>Refreshing RW-OS and rebuilding draws…</p>}
            {rebuildPhase === 'error' && (
              <>
                <h2 style={{ marginTop: 0 }}>Draws were not rebuilt</h2>
                <p style={{ color: '#b71c1c', whiteSpace: 'pre-line' }}>{rebuildError}</p>
                <button type="button" onClick={closeRebuild}>Close</button>
              </>
            )}
            {rebuildPhase === 'done' && rebuildResult && (
              <>
                <h2 style={{ marginTop: 0 }}>{rebuildResult.heading}</h2>
                {rebuildResult.events.map((event) => (
                  <div key={event.eventId}>
                    <strong>{event.name}</strong>
                    <div>{event.teamCount} teams</div>
                    <div>{event.structure}</div>
                    <div>{event.detail}</div>
                    <div>Schedule preserved</div>
                  </div>
                ))}
                <p>{rebuildResult.scheduleNote}</p>
                <button type="button" onClick={closeRebuild}>Close</button>
              </>
            )}
          </div>
        </div>
      )}
    </>
  )
}
