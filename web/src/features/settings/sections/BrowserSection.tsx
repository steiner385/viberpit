/**
 * BrowserSection — which Chrome (through the Claude extension) sessions use.
 *
 * Lists the browsers connected across every account, grouped by account, and
 * lets the owner pick one as preferred, label it, or clear the choice. A probe
 * failure for an account shows as a muted line under that account's group.
 */
import { useState } from 'react'
import {
  useBrowsers, useClearPreferredBrowser, useRefreshBrowsers, useSetPreferredBrowser,
  type BrowserRow, type BrowsersResponse,
} from '@/api/browsers'
import { extractMutationErrorMessage } from '@/api/queryClient'
import { relTime } from '@/lib/relativeTime'
import { Button } from '@/ui/Button'
import { Field } from '@/ui/Field'
import { Input } from '@/ui/Input'

const MAX_LABEL = 60
const EXTENSION_URL = 'https://claude.ai/chrome'

function ConnectedAt({ ms }: { ms: number }) {
  const iso = new Date(ms).toISOString()
  return <time dateTime={iso} title={new Date(ms).toLocaleString()}>connected {relTime(iso)}</time>
}

function LabelEditor({ browser, initial }: { browser: BrowserRow; initial: string }) {
  const set = useSetPreferredBrowser()
  const [label, setLabel] = useState(initial)
  const id = `browser-label-${browser.deviceId}`
  return (
    <form
      className="flex flex-wrap items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault()
        set.mutate({ deviceId: browser.deviceId, account: browser.account, label: label.trim() })
      }}
    >
      <Field label="Label" htmlFor={id} className="min-w-40 flex-1">
        <Input id={id} value={label} maxLength={MAX_LABEL} placeholder={browser.name}
               onChange={(e) => setLabel(e.target.value)} />
      </Field>
      <Button type="submit" size="sm" variant="secondary" disabled={set.isPending}>Save label</Button>
      {set.isError && (
        <p role="alert" className="w-full text-sm text-danger">
          {extractMutationErrorMessage(set.error, 'Could not save the label.')}
        </p>
      )}
    </form>
  )
}

function BrowserItem({ browser, data }: { browser: BrowserRow; data: BrowsersResponse }) {
  const set = useSetPreferredBrowser()
  const pref = data.preferred
  const isPreferred = pref !== null && pref.deviceId === browser.deviceId && pref.account === browser.account
  return (
    <li className="space-y-2 py-2">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="text-sm">
          <span className="font-medium text-ink">{isPreferred && pref.label ? pref.label : browser.name}</span>
          {isPreferred && (
            <span className="ml-2 rounded-full border border-edge px-2 py-0.5 text-xs text-ink">Preferred</span>
          )}
          <span className="text-ink-muted"> · {browser.osPlatform} · <ConnectedAt ms={browser.connectedAt} /></span>
        </div>
        {!isPreferred && (
          <Button type="button" size="sm" variant="secondary" disabled={set.isPending}
                  aria-label={`Use ${browser.name} as preferred`}
                  onClick={() => set.mutate({ deviceId: browser.deviceId, account: browser.account })}>
            Use as preferred
          </Button>
        )}
      </div>
      {isPreferred && <LabelEditor browser={browser} initial={pref.label ?? ''} />}
      {set.isError && !isPreferred && (
        <p role="alert" className="text-sm text-danger">
          {extractMutationErrorMessage(set.error, 'Could not set the preferred browser.')}
        </p>
      )}
    </li>
  )
}

export function BrowserSection() {
  const q = useBrowsers()
  const refresh = useRefreshBrowsers()
  const clear = useClearPreferredBrowser()

  if (q.isPending) return <p className="text-sm text-ink-muted">Loading browsers…</p>
  if (q.isError) return <p role="alert" className="text-sm text-danger">Could not load browsers.</p>
  const data = q.data
  if (!data.enabled) return <p className="text-sm text-ink-muted">Claude in Chrome is off on this server.</p>

  const byAccount = new Map<string, BrowserRow[]>()
  for (const b of data.browsers) byAccount.set(b.account, [...(byAccount.get(b.account) ?? []), b])
  // An account with a probe error but no browsers still shows its error; one with neither is omitted.
  for (const account of Object.keys(data.errors)) if (!byAccount.has(account)) byAccount.set(account, [])
  const pref = data.preferred

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="secondary" disabled={refresh.isPending} onClick={() => refresh.mutate()}>
          Refresh
        </Button>
        {pref && (
          <Button type="button" variant="secondary" disabled={clear.isPending} onClick={() => clear.mutate()}>
            Clear preferred
          </Button>
        )}
      </div>
      {(refresh.isError || clear.isError) && (
        <p role="alert" className="text-sm text-danger">
          {extractMutationErrorMessage(refresh.error ?? clear.error, 'Could not update browsers.')}
        </p>
      )}
      {pref && !pref.online && (
        <p className="text-sm text-warning">Preferred browser offline</p>
      )}

      {byAccount.size === 0 ? (
        <p className="text-sm text-ink-muted">
          No browsers connected. Install the Claude extension and sign in with one of your accounts.{' '}
          <a className="underline" href={EXTENSION_URL} target="_blank" rel="noreferrer">Get the extension</a>
        </p>
      ) : (
        [...byAccount].map(([account, rows]) => (
          <section key={account} role="group" aria-label={account} className="space-y-1">
            <h3 className="text-sm font-medium text-ink">{account}</h3>
            {data.errors[account] && <p className="text-xs text-ink-muted">{data.errors[account]}</p>}
            {rows.length > 0 && (
              <ul className="divide-y divide-edge">
                {rows.map((b) => <BrowserItem key={b.deviceId} browser={b} data={data} />)}
              </ul>
            )}
          </section>
        ))
      )}
    </div>
  )
}
