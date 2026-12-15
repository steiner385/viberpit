// The product Overview's Automation card (product automation policy phase 1
// design §9, reshaped by automation-jobs spec §7): it leads with the product's
// job caps and risk tolerance, then the fleet-only jobs as read-only lines, then
// every other editable `PRODUCT_POLICY_SCHEMA` field inside one collapsed
// Advanced, rendered through the SAME `ConfigInput` the automations Config tab
// uses. It reads `project.automationPolicy` (the raw stored blob, or null when
// the product never opted in) against the server's defaults (Capacity-owned
// dials appear as one read-only line, deprecated ones not at all — spec
// 2026-09-20 D5/D6). Disabled — with an explanatory note — until the product is
// live: the onboarding wizard above it is what gets it there. The one exception
// is Trust (#3449): who is trusted gates PR Doctor and triage from the moment a
// product is registered, so a product mid-onboarding must not be stuck refusing
// its own PRs.
import { Link } from 'react-router-dom'
import { productPath } from '../roadmapNavState'
import type { ConfigField } from '@/api/automations'
import type { CapacityProduct } from '@/api/capacity'
import type { Project, ProductImplementationDecision } from '@/api/pm'
import type { ProductNode } from '@/api/roadmap'
import type { GateSpec } from '@/api/sdlc'
import { usePolicySchema, useUpdateProductPolicy, useProductPolicyCoverage, useProductImplementationPolicy, useSdlcGates, useCapacity, useJobs, useProductLastAction, useOnboarding } from '@/api/hooks'
import { extractMutationErrorMessage } from '@/api/queryClient'
import { ConfigInput } from '@/features/delivery/automation/ConfigInput'
import { automationPath, deliveryPath, jobPath } from '@/features/delivery/deliveryNavState'
import { capOptions, consequenceFor, FLEET_ONLY_JOBS, JOB_CAPS, RISK_TOLERANCE_LABEL, wordForValue } from './productJobCaps'
import { useNow } from '@/hooks/useNow'
import { isValidTimestamp, relTime } from '@/lib/relativeTime'
import { NO_ACTIONS_YET } from '@/features/delivery/jobs/jobText'
import { ONBOARDING_ANCHOR, currentStepLabel } from '@/projects/onboardingSteps'
import { Banner } from '@/ui/Banner'
import { Field } from '@/ui/Field'
import { Select } from '@/ui/Select'
import { SectionHeading } from '@/ui/SectionHeading'
import { Skeleton } from '@/ui/Skeleton'

// The card leads with four job caps (automation-jobs spec §7): the three stored
// policy keys that have a ladder (`productJobCaps.ts` owns the words; `dispatch`
// is one) plus risk tolerance. A field renders ONCE: those keys leave the
// Advanced groups below. Findability (spec 2026-09-12 D9, reshaped by 2026-09-20
// D5): the remaining dials group under four legends, all inside one collapsed
// Advanced. *Queue* holds the rest of what this card OWNS (reach, eligibility);
// rank, cap mode and pin are owned by Delivery → Capacity (`surface: 'capacity'`)
// and appear here as one read-only line; a deprecated field (D6) appears nowhere.
// A key this schema does not yet know about falls into Queue rather than
// vanishing. *Trust* comes first and is editable before the product is live
// (#3449).
// The two auto-escalation dials (#2679) belong beside the ladder top they climb past.
const MODELS_FIELD_KEYS = new Set([
  'default_model', 'ladder_top', 'unattended_model_floor', 'auto_escalate_match',
  'auto_escalate_budget',
])
// The triage dials sit together: auto-accept, its repeat threshold (an int,
// 0 = off, only meaningful while auto-accept is on), and the bot-artifact
// dismissal with its regex list (on by default since #2908). Type, default and
// help come from the server schema; this set only places them.
const GATES_FIELD_KEYS = new Set([
  'triage_auto_accept', 'triage_auto_accept_dispatch_off',
  'triage_auto_accept_repeat', 'triage_dismiss_bot_artifacts', 'triage_bot_artifact_patterns',
  'give_up_after_bounces', 'max_initiatives_in_flight',
])
const TRUST_FIELD_KEYS = new Set(['trusted_authors'])

interface FieldGroups {
  trust: ConfigField[]
  queue: ConfigField[]
  models: ConfigField[]
  gates: ConfigField[]
}

/** Rendered in the Jobs section, so never again in Advanced. */
const JOB_FIELD_KEYS = new Set<string>([...JOB_CAPS.map((c) => c.key), 'risk_tolerance'])

function groupFields(fields: ConfigField[]): FieldGroups {
  const groups: FieldGroups = { trust: [], queue: [], models: [], gates: [] }
  for (const field of fields) {
    if (field.deprecated || field.surface === 'capacity' || JOB_FIELD_KEYS.has(field.key)) continue
    if (TRUST_FIELD_KEYS.has(field.key)) groups.trust.push(field)
    else if (MODELS_FIELD_KEYS.has(field.key)) groups.models.push(field)
    else if (GATES_FIELD_KEYS.has(field.key)) groups.gates.push(field)
    else groups.queue.push(field)
  }
  return groups
}

/** The one sentence that replaces the rank / cap mode / pin controls (spec
 *  2026-09-20 §5.3), read from the capacity READOUT so it shows the effective
 *  cap the governor actually set, not the stored pin. One sentence with middle
 *  dots, the link rendered beside it; never an em dash (house rule). */
function capacityLine(row: CapacityProduct | undefined): string {
  if (!row) return 'Capacity: rank, cap mode, pin and pipeline cap are set on Delivery → Capacity.'
  const rank = row.rank === null ? 'unranked' : `rank ${row.rank}`
  const cap = row.capacityMode === 'pinned' ? `pinned (pin ${row.pin})` : `auto (effective cap ${row.effectiveCap})`
  const pipeline = `pipeline ${row.pipeline}/${row.pipelineCap ?? '∞'}`
  return `Capacity: ${rank} · ${cap} · ${row.inFlight} in flight · ${pipeline}.`
}

function ImplementationEligibility({ label, decision }: { label: string; decision: ProductImplementationDecision }) {
  const reasons = decision.constraints.filter((constraint) => constraint.state !== 'permitted')
  return (
    <div className="flex flex-col gap-1">
      <p className="font-medium">{label}: {decision.state}</p>
      {decision.approvalRequired && <p>Approval required before implementation.</p>}
      {reasons.length > 0 && (
        <ul className="list-disc pl-4">
          {reasons.map((reason) => (
            <li key={reason.code}>
              {reason.link ? <a href={reason.link} className="underline">{reason.text}</a> : reason.text}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

export function AutomationPolicyCard({ product, project }: { product: ProductNode; project: Project }) {
  const { data: schema, isLoading, isError } = usePolicySchema()
  const update = useUpdateProductPolicy(product.slug)
  const coverage = useProductPolicyCoverage(product.slug)
  const implementation = useProductImplementationPolicy(product.slug)
  const live = project.onboardingState === 'live'
  // Names the step that unlocks the card (#3797): a lock that says neither why
  // nor what to do next left products parked in `registered`.
  const onboarding = useOnboarding(product.slug, { enabled: !live })
  const nextStep = onboarding.data ? currentStepLabel(onboarding.data.action, onboarding.data.state) : null
  const productName = product.name ?? product.slug
  const policy = project.automationPolicy ?? {}
  const gates = useSdlcGates()
  // Unpolled: the roadmap card is not a live surface; `QK.capacity` is
  // invalidated by every dial mutation (spec D10), which is what keeps it honest.
  const capacity = useCapacity()
  const jobs = useJobs()
  const lastActionQuery = useProductLastAction(product.slug)
  const lastAction = lastActionQuery.data?.lastAction ?? null
  const hasLast = lastAction !== null && isValidTimestamp(lastAction.at)
  const now = useNow(60_000, hasLast)
  const capacityRow = capacity.data?.products.find((p) => p.slug === product.slug)

  // A failed schema fetch is a real failure, not a slow one: without the banner
  // the card renders its loading skeleton forever, so an operator is left waiting
  // on a request that already gave up (the LeafList idiom).
  if (isError && !schema) {
    return (
      <section aria-labelledby="automation-heading" className="flex flex-col gap-2">
        <SectionHeading id="automation-heading">Automation</SectionHeading>
        <Banner tone="danger" title="Could not load the automation settings.">
          They refresh on their own, so they will fill in once the connection is back.
        </Banner>
      </section>
    )
  }
  if (isLoading || !schema) {
    return (
      <section aria-labelledby="automation-heading">
        <SectionHeading id="automation-heading" className="mb-2">Automation</SectionHeading>
        <Skeleton lines={2} />
      </section>
    )
  }

  // Defaults are for display only; never persist absent keys as explicit choices.
  const effective: Record<string, unknown> = {}
  for (const f of schema) effective[f.key] = policy[f.key] ?? f.default

  // The tolerance the loop ACTS under: the configured value only while the
  // process kill switch is on (server `effective_tolerance`); otherwise cautious.
  const configured = String(effective.risk_tolerance ?? 'cautious')
  const enabled = gates.data?.autoresolveEnabled ?? true
  const acting = enabled ? configured : 'cautious'
  const verdict = (g: GateSpec): string =>
    g.risk === null ? 'Policy-owned' : g.autoResolvesUnder[acting] ? 'Automatic' : 'Waits for you'

  function handleChange(key: string, val: unknown) {
    if (update.isPending) return
    update.mutate({ policy: { [key]: val }, expectedUpdatedAt: project.automationPolicyUpdatedAt })
  }

  function renderField(field: ConfigField) {
    return field.type === 'bool'
      ? (
        <div key={field.key}>
          <ConfigInput field={field} value={effective[field.key]} onChange={handleChange} />
          {field.help && <p className="text-xs text-ink-muted mt-0.5">{field.help}</p>}
        </div>
      )
      : (
        <Field key={field.key} label={field.label} htmlFor={field.key} help={field.help || undefined}>
          <ConfigInput field={field} value={effective[field.key]} onChange={handleChange} />
        </Field>
      )
  }

  const groups = groupFields(schema)
  const fieldByKey = new Map(schema.map((f) => [f.key, f]))
  const riskField = fieldByKey.get('risk_tolerance')

  function renderCap(cap: (typeof JOB_CAPS)[number]) {
    if (!fieldByKey.has(cap.key)) return null
    const current = String(effective[cap.key])
    let options = capOptions(cap.key, jobs.data)
    // The served ladder failed to load: keep the stored value editable over the
    // schema's own choices rather than leaving the cap dead.
    const ladderFailed = options.length === 0 && jobs.isError
    if (ladderFailed) options = (fieldByKey.get(cap.key)?.choices ?? []).map((c) => ({ value: c, word: c }))
    // A stored value the ladder does not know still shows, as itself.
    if (options.length > 0 && !options.some((o) => o.value === current)) options.unshift({ value: current, word: current })
    const promise = jobs.data?.find((j) => j.id === cap.jobId)?.promise
    const consequence = consequenceFor(cap.key, wordForValue(cap.key, current, jobs.data))
      ?? (promise ? `Fleet job: ${promise}` : undefined)
    return (
      <Field
        key={cap.key} label={cap.label} htmlFor={cap.key}
        help={ladderFailed
          ? 'Could not load the job levels, so the stored values show. They refresh on their own.'
          : consequence && <span className="text-ink">{consequence}</span>}
      >
        {options.length === 0
          ? <Select id={cap.key} disabled><option>Loading…</option></Select>
          : (
            <Select id={cap.key} value={current} onChange={(e) => handleChange(cap.key, e.target.value)}>
              {options.map((o) => <option key={o.value} value={o.value}>{o.word}</option>)}
            </Select>
          )}
      </Field>
    )
  }

  return (
    <section aria-labelledby="automation-heading" className="flex flex-col gap-2">
      <SectionHeading id="automation-heading">Automation</SectionHeading>
      {/* This has to outrank the quiet muted-text treatment below: a fine-print
          line at the top of a long card reads as boilerplate, so people scroll
          past it, hit a wall of disabled fields lower down, and report it as
          broken (#2094). A banner is the loud version of the same `!live` gate. */}
      {!live && (
        <Banner
          tone="info"
          title={nextStep
            ? `Available once ${productName} is live — next step: ${nextStep}.`
            : `Available once ${productName} is live.`}
          actions={(
            <Link to={`${productPath(product.slug)}?tab=overview#${ONBOARDING_ANCHOR}`}
                  className="text-sm text-accent hover:underline">
              Go to onboarding →
            </Link>
          )}
          className="sticky top-0 z-raised"
        >
          These settings unlock when onboarding finishes. Trusted authors can be edited now: PR Doctor
          only works on PRs by trusted authors, so set them while the product onboards.
        </Banner>
      )}
      {/* A rejected save must say so: without it the control springs back to its
          old value on the next refetch with no explanation of why. */}
      {update.isError && (
        <Banner
          tone="danger"
          title={extractMutationErrorMessage(update.error, 'Could not save the automation settings')}
        />
      )}
      {/* Keyed on dispatch, not a null policy: a new product's policy is seeded with
          the fleet's trusted authors (#3449) and still has dispatch unset. */}
      {live && project.automationPolicy?.dispatch === undefined && (
        <p className="text-sm text-ink-muted">
          Keep work moving is Off until you choose a level for it.
        </p>
      )}
      {/* A native fieldset disables every descendant control at once — ConfigInput
          itself carries no `disabled` prop (it is shared verbatim with the
          automations Config tab, which never disables a field). */}
      <fieldset disabled={!live || update.isPending} className="flex flex-col gap-3 disabled:opacity-60">
        <legend className="text-sm font-medium">Jobs</legend>
        {JOB_CAPS.map(renderCap)}
        {riskField && renderField({ ...riskField, label: RISK_TOLERANCE_LABEL })}
      </fieldset>
      {/* The fleet-only jobs: a product cannot narrow them, so they are read here
          and moved on Delivery. */}
      <ul aria-label="Fleet jobs" className="flex flex-col gap-1 text-sm">
        {FLEET_ONLY_JOBS.map(({ id, label }) => {
          const rung = jobs.data?.find((j) => j.id === id)?.rung
          return (
            <li key={id} className="flex flex-wrap items-baseline gap-x-2">
              <span className="font-medium">{label}</span>
              <span className="text-ink-muted">{rung ? `${rung}, set for the whole fleet` : 'Set for the whole fleet'}</span>
              <Link to={jobPath(id)} className="text-accent hover:underline">See on Delivery</Link>
            </li>
          )
        })}
      </ul>
      {lastActionQuery.data && (
        <p className="text-xs text-ink-muted" data-testid="product-last-action">
          {hasLast && lastAction ? (
            <Link to={`${automationPath(lastAction.automationId)}?tab=events`} className="hover:underline" title={lastAction.at}>
              last: {lastAction.text} {relTime(lastAction.at, now || undefined)}
            </Link>
          ) : NO_ACTIONS_YET}
        </p>
      )}
      <details open={!live} className="rounded border border-edge px-3 py-2">
        <summary className="cursor-pointer text-sm font-medium">Advanced</summary>
        <div className="mt-2 flex flex-col gap-4">
          {groups.trust.length > 0 && (
            <fieldset disabled={update.isPending} className="flex flex-col gap-3 disabled:opacity-60">
              <legend className="text-sm font-medium">Trust</legend>
              {groups.trust.map(renderField)}
            </fieldset>
          )}
          <fieldset disabled={!live || update.isPending} className="flex flex-col gap-4 disabled:opacity-60">
            <fieldset className="flex flex-col gap-3">
              <legend className="text-sm font-medium">Queue</legend>
              {groups.queue.map(renderField)}
            </fieldset>
            {groups.models.length > 0 && (
              <fieldset className="flex flex-col gap-3">
                <legend className="text-sm font-medium">Models</legend>
                {groups.models.map(renderField)}
              </fieldset>
            )}
            {groups.gates.length > 0 && (
              <fieldset className="flex flex-col gap-3">
                <legend className="text-sm font-medium">Gates</legend>
                {groups.gates.map(renderField)}
              </fieldset>
            )}
          </fieldset>
        <section aria-labelledby="implementation-policy-heading" className="flex flex-col gap-2 border-t border-edge pt-3">
          <h4 id="implementation-policy-heading" className="text-sm font-medium">Issue implementation eligibility</h4>
          {implementation.isPending ? (
            <p className="text-sm text-ink-muted" role="status">Checking implementation policy…</p>
          ) : implementation.isError || !implementation.data ? (
            <p className="text-sm text-ink-muted" role="status">Implementation policy is unavailable.</p>
          ) : (
            <>
              <p className="text-sm text-ink-muted">{implementation.data.explanation}</p>
              <p className="text-xs text-ink-muted">
                Observed <time dateTime={implementation.data.observedAt}>{implementation.data.observedAt}</time>
              </p>
              <p className="text-sm text-ink-muted">
                Manual implementation is a one-time request. It does not turn on automatic dispatch or bypass required checks.
              </p>
              {implementation.data.repositories.length === 0 ? (
                <p className="text-sm text-ink-muted">No repository implementation decisions are available.</p>
              ) : (
                <ul className="flex flex-col gap-3 text-sm">
                  {implementation.data.repositories.map((repo) => (
                    <li key={repo.requestedRepo} className="min-w-0 break-words flex flex-col gap-2">
                      <p className="font-medium">{repo.requestedRepo}</p>
                      <ImplementationEligibility label="Automatic implementation" decision={repo.decisions.automaticImplementation} />
                      <ImplementationEligibility label="Automatic proposals" decision={repo.decisions.automaticProposal} />
                      <ImplementationEligibility label="Manual implementation" decision={repo.decisions.manualImplementation} />
                      {[...new Set(Object.values(repo.decisions)
                        .filter((decision) => decision.remainingChecks.length > 0)
                        .map((decision) => decision.note))].map((note) => (
                        <p key={note} className="text-xs text-ink-muted">{note}</p>
                      ))}
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </section>
        <section aria-labelledby="repository-coverage-heading" className="flex flex-col gap-2 border-t border-edge pt-3">
          <h4 id="repository-coverage-heading" className="text-sm font-medium">Repository coverage</h4>
          {coverage.isPending ? (
            <p className="text-sm text-ink-muted" role="status">Checking repository coverage…</p>
          ) : coverage.isError || !coverage.data ? (
            <p className="text-sm text-ink-muted" role="status">Repository coverage is unavailable.</p>
          ) : (
            <>
              <p className="text-sm text-ink-muted">{coverage.data.explanation}</p>
              <p className="text-xs text-ink-muted">
                Observed <time dateTime={coverage.data.observedAt}>{coverage.data.observedAt}</time>
              </p>
              {coverage.data.repositories.length === 0 ? (
                <p className="text-sm text-ink-muted">No repositories are registered for this product.</p>
              ) : (
                <ul className="flex flex-col gap-3 text-sm">
                  {coverage.data.repositories.map((repo) => (
                    <li key={repo.requestedRepo} className="min-w-0 break-words">
                      <p className="font-medium">{repo.requestedRepo} · {repo.state}</p>
                      {repo.canonicalRepo && repo.canonicalRepo !== repo.requestedRepo && (
                        <p className="text-ink-muted">Canonical repository: {repo.canonicalRepo}</p>
                      )}
                      <p>{repo.reason}</p>
                      {repo.candidates.length > 0 && (
                        <ul aria-label={`Registered products for ${repo.requestedRepo}`} className="flex flex-wrap gap-x-3 gap-y-1">
                          {repo.candidates.map((candidate) => (
                            <li key={candidate.id}>
                              <Link to={productPath(candidate.slug)} className="underline">{candidate.slug}</Link>
                            </li>
                          ))}
                        </ul>
                      )}
                      {repo.unresolvedRepos.length > 0 && (
                        <p className="text-ink-muted">Unverified registrations: {repo.unresolvedRepos.join(', ')}</p>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </section>
        </div>
      </details>
      {/* Informational, not a control: it stays enabled and visible even while
          the fieldset above it is disabled (spec 2026-09-20 D5). */}
      <p className="text-xs text-ink-muted">
        {capacityLine(capacityRow)}{' '}
        <Link to={deliveryPath('capacity')} className="text-accent hover:underline">Adjust on Delivery → Capacity</Link>
      </p>
      {/* Every gate the tolerance governs, with what the selected level does to it
          (spec 2026-09-14 §11, built by 2026-09-17 D5). The verdict column is the
          answer to "if I pick balanced, what stops asking me?". */}
      <section aria-labelledby="gates-heading" className="mt-2 flex flex-col gap-2 border-t border-edge pt-3">
        <h4 id="gates-heading" className="text-sm font-medium">Gates under {configured}</h4>
        {!enabled && configured !== 'cautious' && (
          <Banner tone="info" title="Auto-resolve is switched off for this deployment, so every gate waits for you." />
        )}
        {gates.isPending ? (
          <p className="text-sm text-ink-muted" role="status">Checking gates…</p>
        ) : gates.isError || !gates.data ? (
          <p className="text-sm text-ink-muted" role="status">Gate list is unavailable.</p>
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs uppercase text-ink-muted">
                <th scope="col" className="pb-1 font-medium">Gate</th>
                <th scope="col" className="pb-1 font-medium">Risk</th>
                <th scope="col" className="pb-1 font-medium">Under {acting}</th>
              </tr>
            </thead>
            <tbody>
              {gates.data.gates.map((g) => (
                <tr key={g.id} className="border-t border-edge align-top">
                  <td className="py-1 pr-2">
                    <p>{g.label}</p>
                    <p className="text-xs text-ink-muted">{g.action}</p>
                  </td>
                  {/* A `risk: null` row is not "no risk": it is owned by a policy
                      knob rather than the tolerance, which the verdict column
                      spells out as "Policy-owned". */}
                  <td className="py-1 pr-2 text-ink-muted">{g.risk ?? 'policy'}</td>
                  <td className="py-1">{verdict(g)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </section>
  )
}
