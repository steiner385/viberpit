/**
 * PermissionRulesSection — list, edit and revoke the standing "Always allow…"
 * rules (spec 2026-10-11-always-allow-permission-rules §6). The server owns
 * matching, descriptions and risk; this only renders and forwards edits.
 */
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { apiErrorCode, apiErrorDetail } from '@/api/client'
import { usePermissionRules, useUpdatePermissionRule } from '@/api/hooks'
import type { RuleWire } from '@/api/types'
import { relTime, isValidTimestamp } from '@/lib/relativeTime'
import { Button } from '@/ui/Button'
import { Input } from '@/ui/Input'
import { RULE_SCOPE_LABEL, hitsLabel } from '@/features/permissionRules/ruleScopeLabel'
import { useRevokeRule } from '@/features/permissionRules/useRevokeRule'

const when = (iso: string | null) => (isValidTimestamp(iso) ? relTime(iso) : 'never')

function RuleRow({ rule }: { rule: RuleWire }) {
  const update = useUpdatePermissionRule()
  const { onRevoke, revokeError, dialog } = useRevokeRule(rule.id)
  const [editing, setEditing] = useState(false)
  const [pattern, setPattern] = useState(rule.pattern)
  const [error, setError] = useState<string | null>(null)
  // Set => awaiting explicit confirm, but only for the exact pattern the server reviewed.
  const [needsConfirm, setNeedsConfirm] = useState<{ pattern: string; reasons: string[] } | null>(null)
  const reasons = needsConfirm && needsConfirm.pattern === pattern ? needsConfirm.reasons : null

  const close = () => { setEditing(false); setError(null); setNeedsConfirm(null) }
  const save = async (confirmed: boolean) => {
    setError(null)
    const sent = pattern
    try {
      await update.mutateAsync(confirmed ? { id: rule.id, pattern: sent, confirm: true } : { id: rule.id, pattern: sent })
      close()
    } catch (err) {
      const d = apiErrorDetail(err)
      if (apiErrorCode(err) === 'RULE_NEEDS_CONFIRMATION') {
        setNeedsConfirm({ pattern: sent, reasons: d.reasons ?? [] })
        return
      }
      setNeedsConfirm(null)
      setError([d.message, ...(d.reasons ?? [])].filter(Boolean).join(' ') || 'Could not update the rule.')
    }
  }
  return (
    <li data-testid={`rule-${rule.id}`} className="rounded border border-edge px-3 py-2 text-sm space-y-1">
      {editing ? (
        <div className="space-y-2">
          <label className="flex flex-col gap-0.5">
            <span className="text-xs text-ink-muted">Pattern</span>
            <Input
              className="font-mono"
              value={pattern}
              disabled={update.isPending}
              onChange={(e) => { setPattern(e.target.value); setNeedsConfirm(null) }}
            />
          </label>
          {reasons && (
            <ul className="text-xs text-warning list-disc pl-4">
              {reasons.map((r) => <li key={r}>{r}</li>)}
            </ul>
          )}
          {error && <p role="alert" className="text-xs text-danger">{error}</p>}
          <div className="flex gap-2">
            <Button size="sm" disabled={update.isPending || !pattern.trim()} onClick={() => void save(reasons !== null)}>
              {reasons !== null ? 'Save anyway' : 'Save'}
            </Button>
            <Button size="sm" variant="secondary" onClick={close}>Cancel</Button>
          </div>
        </div>
      ) : (
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <code className="font-mono break-all">{rule.pattern}</code>
            <div className="text-xs text-ink-muted">{rule.description}</div>
            <div className="text-xs text-ink-muted">by {rule.createdBy} · {when(rule.createdAt)}</div>
            <div className="text-xs text-ink-muted">{hitsLabel(rule.hitCount)} · last {when(rule.lastHitAt)}</div>
          </div>
          <div className="flex gap-1 shrink-0">
            <Button size="sm" variant="secondary" onClick={() => { setPattern(rule.pattern); setEditing(true) }}>Edit</Button>
            <Button size="sm" variant="secondary" onClick={() => void onRevoke()}>Revoke</Button>
          </div>
        </div>
      )}
      {revokeError && <p role="alert" className="text-xs text-danger">{revokeError}</p>}
      {dialog}
    </li>
  )
}

function Group({ title, rules }: { title: React.ReactNode; rules: RuleWire[] }) {
  if (rules.length === 0) return null
  return (
    <section className="space-y-1">
      <h4 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">{title}</h4>
      <ul className="space-y-1">{rules.map((r) => <RuleRow key={r.id} rule={r} />)}</ul>
    </section>
  )
}

export function PermissionRulesSection() {
  const { data: rules = [], isLoading, isError } = usePermissionRules()
  if (isLoading) return <div className="text-sm text-ink-muted">Loading rules…</div>
  if (isError && rules.length === 0) return <p role="alert" className="text-sm text-danger">Could not load the rules.</p>

  const global = rules.filter((r) => r.scope === 'global')
  const byKey = (scope: RuleWire['scope']) => {
    const groups = new Map<string, RuleWire[]>()
    for (const r of rules.filter((x) => x.scope === scope)) {
      const key = r.scopeKey ?? ''
      groups.set(key, [...(groups.get(key) ?? []), r])
    }
    return groups
  }
  const repos = byKey('repo')
  const sessions = byKey('session')

  return (
    <div className="space-y-4">
      <p className="text-xs text-ink-muted">
        Repo and All-sessions rules apply on every host and account. Only a person can create one — never the assistant or automations.
      </p>
      {rules.length === 0 ? (
        <p className="text-sm text-ink-muted">
          No standing rules yet. Choose <strong>Always allow…</strong> on a permission card to create one.
        </p>
      ) : (
        <>
          <Group title={RULE_SCOPE_LABEL.global} rules={global} />
          {repos.size > 0 && (
            <section className="space-y-2">
              <h4 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">Repos</h4>
              {[...repos].map(([key, rs]) => (
                <div key={key} className="space-y-1 pl-2">
                  <h5 className="text-xs font-mono opacity-80">{key}</h5>
                  <ul className="space-y-1">{rs.map((r) => <RuleRow key={r.id} rule={r} />)}</ul>
                </div>
              ))}
            </section>
          )}
          {sessions.size > 0 && (
            <section className="space-y-2">
              <h4 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">Sessions</h4>
              {[...sessions].map(([key, rs]) => (
                <div key={key} className="space-y-1 pl-2">
                  {key && (
                    <h5 className="text-xs">
                      <Link to={`/sessions/${key}`} className="font-mono text-accent hover:underline">{key.slice(0, 8)}</Link>
                    </h5>
                  )}
                  <ul className="space-y-1">{rs.map((r) => <RuleRow key={r.id} rule={r} />)}</ul>
                </div>
              ))}
            </section>
          )}
        </>
      )}
    </div>
  )
}
