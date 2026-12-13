/**
 * The Config tab: an automation's `configSchema` rendered as controls that
 * patch on every change. Moved from `AutomationCard.tsx` (`ConfigPanel`,
 * `ConfigInput`, `RepoMultiselect`, `RepoNumberMap`) onto `Field`/`Input`/
 * `Select`/`Checkbox` — same live-patch-on-change behaviour. `ConfigInput`
 * itself now lives in `ConfigInput.tsx`, exported for the product policy
 * phase 1 `AutomationPolicyCard` to reuse.
 */
import { useState } from 'react'
import { Link } from 'react-router-dom'
import type { Automation, ConfigField } from '@/api/automations'
import { usePatchAutomation } from '@/api/hooks'
import { Field } from '@/ui/Field'
import { ConfigInput } from './ConfigInput'
import { deliveryPath } from '../deliveryNavState'
import { storageKey } from '@/lib/storageKey'

/** Whether an engine's "Advanced (N)" fold was left open — remembered per engine (#3758). */
const advancedOpenKey = (id: string) => storageKey(`config.advancedOpen.${id}`)
function readAdvancedOpen(id: string): boolean {
  try { return localStorage.getItem(advancedOpenKey(id)) === 'true' } catch { return false }
}
function writeAdvancedOpen(id: string, open: boolean): void {
  try {
    if (open) localStorage.setItem(advancedOpenKey(id), 'true')
    else localStorage.removeItem(advancedOpenKey(id))
  } catch { /* storage unavailable */ }
}

export function ConfigPanel({ automation: a }: { automation: Automation }) {
  const patch = usePatchAutomation()
  const [localConfig, setLocalConfig] = useState<Record<string, unknown>>(() => {
    const init: Record<string, unknown> = {}
    for (const f of a.configSchema) {
      init[f.key] = a.config[f.key] ?? f.default
    }
    return init
  })

  function handleChange(key: string, val: unknown) {
    const next = { ...localConfig, [key]: val }
    setLocalConfig(next)
    patch.mutate({ id: a.id, body: { config: next } })
  }

  // The per-repo weight/cap widgets render one input per selected repo, so they
  // track the live `enabled_repos` value (which the user can edit in the same panel).
  const enabledRepos = Array.isArray(localConfig['enabled_repos'])
    ? (localConfig['enabled_repos'] as string[])
    : []

  // A deprecated dial is hidden, not read-only (spec 2026-09-20 D6): there is nothing to set anywhere.
  const visible = a.configSchema.filter((field) => !field.deprecated)
  // Essentials first; the rest fold under "Advanced (N)". A schema that flags
  // none renders flat, exactly as before.
  const essentials = visible.filter((field) => field.essential)
  const advanced = essentials.length > 0 ? visible.filter((field) => !field.essential) : []
  const primary = essentials.length > 0 ? essentials : visible

  function renderField(field: ConfigField) {
    if (field.surface === 'capacity') {
      // Owned by Delivery → Capacity (spec 2026-09-20 D7): shown, never
      // edited here. Reads the live `a.config` prop, not `localConfig`
      // (the mount-time edit buffer) — this value is owned by another
      // page, so it can change under this card without a re-mount.
      return (
        <div key={field.key} className="flex flex-col gap-0.5">
          <p className="text-sm font-medium text-ink">{field.label}</p>
          <p className="text-sm text-ink">{String(a.config[field.key] ?? field.default ?? '—')}</p>
          <p className="text-xs text-ink-muted">
            {field.help}{field.help ? ' ' : ''}
            <Link to={deliveryPath('capacity')} className="text-accent hover:underline">Set on Delivery → Capacity</Link>
          </p>
        </div>
      )
    }
    if (field.type === 'bool') {
      return (
        <div key={field.key}>
          <ConfigInput field={field} value={localConfig[field.key]} onChange={handleChange} enabledRepos={enabledRepos} />
          {field.help && <p className="text-xs text-ink-muted mt-0.5">{field.help}</p>}
        </div>
      )
    }
    return (
      <Field key={field.key} label={field.label} htmlFor={field.key} help={field.help || undefined}>
        <ConfigInput field={field} value={localConfig[field.key]} onChange={handleChange} enabledRepos={enabledRepos} />
      </Field>
    )
  }

  // The tab is the heading (docs/PAGE-TABS.md §7): no "Configuration" label
  // restating it above the fields.
  return (
    <section aria-label="Configuration">
      <div className="space-y-3">{primary.map(renderField)}</div>
      {advanced.length > 0 && (
        <details
          className="mt-4"
          open={readAdvancedOpen(a.id)}
          onToggle={(e) => writeAdvancedOpen(a.id, e.currentTarget.open)}
        >
          <summary className="cursor-pointer text-sm font-medium">Advanced ({advanced.length})</summary>
          <div className="space-y-3 mt-3">{advanced.map(renderField)}</div>
        </details>
      )}
    </section>
  )
}
