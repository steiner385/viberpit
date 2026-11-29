import { useState } from 'react'
import { Check, CircleHelp, CircleSlash, Copy, KeyRound, Minus, type LucideIcon } from 'lucide-react'
import { useAccountParity, useLiftConnector, useRefreshAccountParity } from '@/api/hooks'
import { apiErrorCode } from '@/api/client'
import type { ParityCellState, ParityRow } from '@/api/types'
import { useConfirm } from '@/ui/useConfirm'
import { McpAuthFlow } from './McpAuthFlow'

const CLAUDE_AI_CONNECTORS = 'https://claude.ai/settings/connectors'

// Every state is an icon AND a word: colour is decoration only (WCAG 1.4.1).
const CELL: Record<ParityCellState, { icon: LucideIcon; label: string; tone: string }> = {
  present: { icon: Check, label: 'Connected', tone: 'text-success' },
  missing: { icon: Minus, label: 'Missing', tone: 'text-warning' },
  not_eligible: { icon: CircleSlash, label: 'Not eligible', tone: 'text-ink-muted' },
  needs_relogin: { icon: KeyRound, label: 'Needs re-login', tone: 'text-warning' },
  unknown: { icon: CircleHelp, label: 'Unknown', tone: 'text-ink-muted' },
  private_copy: { icon: Copy, label: 'Private copy', tone: 'text-ink-muted' },
}

const KINDS: { kind: ParityRow['kind']; title: string }[] = [
  { kind: 'connector', title: 'Connectors' },
  { kind: 'skill', title: 'Skills' },
  { kind: 'agent', title: 'Agents' },
]

const IDENTITY_LABEL: Record<ParityRow['identity'], string> = {
  shared: 'Shared (one sign-in)',
  per_account: 'Per account',
  lifted_pending: 'Lifted — sign in to finish',
}

const LIFT_ERRORS: Record<string, string> = {
  confirm_required: 'Confirmation is required.',
  worker_read_only: 'This host is read-only; lift it from the primary host.',
  no_url: 'This connector has no URL, so it cannot be shared.',
  invalid_config: 'This connector’s URL is not valid for a shared server.',
  config_unreadable: 'The shared MCP config could not be read.',
}

function liftErrorMessage(err: unknown): string {
  const code = apiErrorCode(err)
  if (code !== null && Object.hasOwn(LIFT_ERRORS, code)) return LIFT_ERRORS[code]
  return 'Could not share this connector.'
}

function without(map: Record<string, string>, key: string): Record<string, string> {
  return Object.fromEntries(Object.entries(map).filter(([k]) => k !== key))
}

function Cell({ state, account, row }: { state: ParityCellState | undefined; account: string; row: ParityRow }) {
  const def = CELL[state ?? 'unknown']
  const Icon = def.icon
  return (
    <td className="px-2 py-2 align-top text-xs">
      <span className={`inline-flex items-center gap-1 ${def.tone}`}>
        <Icon size={14} aria-hidden="true" />
        <span>{def.label}</span>
      </span>
      {state === 'missing' && row.kind === 'connector' && (
        <div className="mt-1 space-y-0.5">
          <a
            href={CLAUDE_AI_CONNECTORS}
            target="_blank"
            aria-label={`Open on claude.ai: ${row.label} for ${account}`}
            rel="noopener noreferrer"
            className="text-accent hover:underline"
          >
            Open on claude.ai
          </a>
          <p className="text-ink-muted">Sign in to {account} on claude.ai first</p>
        </div>
      )}
    </td>
  )
}

export default function AccountParitySection() {
  const { data, isLoading, isError, isFetching, refetch } = useAccountParity()
  const refreshParity = useRefreshAccountParity()
  const lift = useLiftConnector()
  const { confirm, dialog } = useConfirm()
  const [errors, setErrors] = useState<Record<string, string>>({})
  // Server names lifted this visit that still need a sign-in.
  const [signIn, setSignIn] = useState<Record<string, string>>({})

  if (isLoading) return <div className="text-sm text-ink-muted p-4">Loading…</div>
  if (isError || !data) {
    return (
      <p className="p-4 text-sm text-danger" role="alert">
        Couldn’t load account parity. Try Refresh in a moment.
      </p>
    )
  }

  async function startLift(row: ParityRow) {
    const ok = await confirm({
      title: `Use ${row.label} in all sessions?`,
      description:
        `Every session on every account will use one sign-in for ${row.label}. ` +
        `Accounts connected to a different ${row.label} account will lose that access in ViberPit sessions.`,
      confirmLabel: 'Use in all sessions',
      tone: 'warning',
    })
    if (!ok) return
    setErrors((e) => without(e, row.key))
    lift.mutate(
      { key: row.key },
      {
        onSuccess: (res) => setSignIn((s) => ({ ...s, [row.key]: res.server_name })),
        onError: (err) => setErrors((e) => ({ ...e, [row.key]: liftErrorMessage(err) })),
      },
    )
  }

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <p className="text-xs text-ink-muted flex-1 min-w-[12rem]">
          Which connectors, skills and agents each account can use. Skills and agents are shared by
          every account; a connector is shared once you use it in all sessions.
        </p>
        <button
          type="button"
          onClick={() => refreshParity.mutate()}
          disabled={isFetching || refreshParity.isPending}
          className="rounded border border-edge-strong px-2 py-1 text-xs hover:bg-surface-raised disabled:opacity-40"
        >
          Refresh
        </button>
      </div>
      {KINDS.map(({ kind, title }) => {
        const rows = data.rows.filter((r) => r.kind === kind)
        if (rows.length === 0) return null
        return (
          <div key={kind} className="mb-4 overflow-x-auto">
            <table className="w-full text-left text-sm">
              <caption className="mb-1 text-left text-sm font-medium">{title}</caption>
              <thead>
                <tr className="border-b border-edge text-xs text-ink-muted">
                  <th scope="col" className="px-2 py-1 font-normal">Name</th>
                  {data.accounts.map((a) => (
                    <th key={a} scope="col" className="px-2 py-1 font-normal">{a}</th>
                  ))}
                  <th scope="col" className="px-2 py-1 font-normal"><span className="sr-only">Actions</span></th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.key} className="border-b border-edge align-top">
                    <th scope="row" className="px-2 py-2 text-left font-normal">
                      <div className="font-medium break-all">{row.label}</div>
                      <span className="text-xs px-1.5 py-0.5 rounded-full border border-edge text-ink-muted">
                        {IDENTITY_LABEL[row.identity]}
                      </span>
                    </th>
                    {data.accounts.map((a) => (
                      <Cell key={a} state={row.cells[a]} account={a} row={row} />
                    ))}
                    <td className="px-2 py-2 align-top text-xs font-normal">
                      {row.kind === 'connector' && row.identity === 'per_account' && (
                        <button
                          type="button"
                          aria-label={`Use in all sessions: ${row.label}`}
                          disabled={lift.isPending}
                          onClick={() => void startLift(row)}
                          className="rounded border border-edge-strong px-2 py-1 text-xs font-normal hover:bg-surface-raised disabled:opacity-40"
                        >
                          Use in all sessions
                        </button>
                      )}
                      {row.identity === 'lifted_pending' && row.server_name && !signIn[row.key] && (
                        <button
                          type="button"
                          aria-label={`Finish sign-in: ${row.label}`}
                          onClick={() => setSignIn((s) => ({ ...s, [row.key]: row.server_name as string }))}
                          className="rounded border border-edge-strong px-2 py-1 text-xs font-normal hover:bg-surface-raised"
                        >
                          Finish sign-in
                        </button>
                      )}
                      {errors[row.key] && (
                        <p className="mt-1 text-xs text-danger" role="alert">{errors[row.key]}</p>
                      )}
                      {signIn[row.key] && (
                        <div className="mt-1">
                          <p className="text-xs text-ink-muted">
                            Shared. Sign in once to finish setting up {signIn[row.key]}.
                          </p>
                          <McpAuthFlow server={signIn[row.key]} accounts={[]} />
                          <button
                            type="button"
                            onClick={() => {
                              setSignIn((s) => without(s, row.key))
                              void refetch()
                            }}
                            className="mt-1 rounded border border-edge px-2 py-1 text-xs hover:bg-surface-raised"
                          >
                            Done
                          </button>
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      })}
      {data.rows.length === 0 && (
        <p className="text-sm text-ink-muted p-4">Nothing to compare yet.</p>
      )}
      {dialog}
    </div>
  )
}
