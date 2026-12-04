/**
 * J8 + SC 4.1.3 — lose the connection, then get it back, by ear (#1416).
 *
 * "The outage and the recovery are both announced." Two surfaces carry it:
 *  - `DaemonRestartBanner`, the app-level banner (in the shell's BannerStack)
 *    for an unreachable or restarting daemon — airplane mode lands here, since
 *    the /healthz poll fails;
 *  - `StatusBar`, the open session's status strip, for its own socket.
 * The reachability hooks are stubbed the way DaemonRestartBanner.test.tsx does.
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { render } from '@testing-library/react'
import { BannerStack } from '@/ui/BannerStack'
import { Banner } from '@/ui/Banner'
import { DaemonRestartBanner, RECOVERED_COPY, RESTARTING_COPY, UNREACHABLE_COPY } from '@/shell/DaemonRestartBanner'
import { StatusBar } from '@/features/sessions/StatusBar'
import * as reachable from '@/hooks/useDaemonReachable'
import * as epochRestart from '@/hooks/useEpochRestart'
import { announcements, settle, startReader, virtual } from './sr'

afterEach(async () => {
  await virtual.stop()
  vi.restoreAllMocks()
})

/** The banner as the shell mounts it: one item in the BannerStack. */
const stack = () => <BannerStack items={[{ id: 'daemon', priority: 90, tone: 'danger', node: <DaemonRestartBanner /> }]} />

async function daemonBanner() {
  const ok = vi.spyOn(reachable, 'useDaemonReachable').mockReturnValue(true)
  const restarting = vi.spyOn(epochRestart, 'useEpochRestart').mockReturnValue(false)
  const { rerender } = render(stack())
  await startReader()
  const set = async (state: { ok: boolean; restarting?: boolean }) => {
    ok.mockReturnValue(state.ok)
    restarting.mockReturnValue(state.restarting ?? false)
    rerender(stack())
    await settle()
  }
  return { set }
}

describe('J8 — the daemon banner', () => {
  it('says nothing while the daemon is healthy', async () => {
    const d = await daemonBanner()
    await d.set({ ok: true })
    expect(await announcements()).toEqual([])
  })

  it('announces the outage once, then the recovery once', async () => {
    const d = await daemonBanner()
    await d.set({ ok: false })
    await d.set({ ok: false }) // the 10 s poll fails again: nothing new to say
    expect(await announcements()).toEqual([`polite: ${UNREACHABLE_COPY}`])
    await d.set({ ok: true })
    expect(await announcements()).toEqual([`polite: ${UNREACHABLE_COPY}`, `polite: ${RECOVERED_COPY}`])
  })

  it('a planned restart is announced as a restart, and its end as the recovery', async () => {
    const d = await daemonBanner()
    await d.set({ ok: true, restarting: true })
    await d.set({ ok: true })
    expect(await announcements()).toEqual([`polite: ${RESTARTING_COPY}`, `polite: ${RECOVERED_COPY}`])
  })
})

describe('J8 — the session status strip', () => {
  const bar = (connectionState: string) => <StatusBar status={{ state: 'idle', count: 0 }} connectionState={connectionState} />

  it('announces the socket dropping, and re-reads the status without it on recovery', async () => {
    const { rerender } = render(bar('connected'))
    await startReader()
    rerender(bar('reconnecting'))
    await settle()
    rerender(bar('connected'))
    await settle()
    const said = await announcements()
    expect(said).toHaveLength(2)
    expect(said[0]).toMatch(/^polite: .*Reconnecting…$/)
    // The recovery is the status read again with the connection note gone. It is
    // not an explicit "reconnected" — see the report for #1416.
    expect(said[1]).toMatch(/^polite: /)
    expect(said[1]).not.toContain('Reconnecting')
  })
})

describe('J8 — negative control: the banner as it was before #1416', () => {
  // The banner itself as the live region, mounted only while the daemon is down.
  function OldDaemonBanner({ down }: { down: boolean }) {
    return down ? <Banner tone="warning" title={UNREACHABLE_COPY} /> : null
  }
  const oldStack = (down: boolean) => (
    <BannerStack items={[{ id: 'daemon', priority: 90, tone: 'danger', node: <OldDaemonBanner down={down} /> }]} />
  )

  it('neither the outage nor the recovery is announced', async () => {
    const { rerender } = render(oldStack(false))
    await startReader()
    rerender(oldStack(true))
    await settle()
    rerender(oldStack(false))
    await settle()
    expect(await announcements()).toEqual([])
  })
})
