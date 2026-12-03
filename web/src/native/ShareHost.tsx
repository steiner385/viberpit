import * as React from 'react'
import { useNavigate } from 'react-router-dom'
import { useEngineOffers, useSessions } from '@/api/hooks'
import { INACTIVE_SESSION_STATUSES, isPreSpawnStatus, type AgentEngine } from '@/api/types'
import { toastRefused, uploadAttachmentFile } from '@/features/sessions/composer/useImageAttachments'
import { seedSessionDraft, type DraftAttachment } from '@/features/sessions/composer/useSessionDraft'
import { dispatchEngine, getPreferredEngine } from '@/lib/enginePreference'
import { isPendingSessionId } from '@/lib/pendingSessions'
import { displayNameOf } from '@/session/displayName'
import { sessionPath } from '@/session/sessionNavState'
import { needsYou } from '@/session/triageTier'
import { useOpenSessionId } from '@/shell/openSessionId'
import { useComposerAttachRegistration } from '@/shell/sessionGestures'
import { getNativeBridge } from './bridge'
import { parseShare, readSharedFile, sharedFileName, type PendingShare } from './shareTransfer'
import { ShareSheet, type ShareTarget } from './ShareSheet'

export interface ShareHostProps {
  /** Bumped by the shell's `shareReady` nudge: pull again. */
  nudge: number
  /** "New session": the shell hands the share to the dispatch bar. */
  onShareToNewSession: (text: string, attachments: DraftAttachment[]) => void
}

type Target = 'new' | { id: string; engine: AgentEngine }

/**
 * The Android share target's web half (lazy, inside `NativeHost`). Pulls this
 * server's pending share — on mount, on the shell's `shareReady` nudge and when the
 * page comes back into view, one pull at a time — and lets the user send it to a
 * new session or a live one. The files go through the web's own upload code with
 * the target's engine; the shell is told `finishShare` once routing succeeded or the
 * user cancelled. Anything failing before that leaves the share for its TTL.
 */
export default function ShareHost({ nudge, onShareToNewSession }: ShareHostProps) {
  const navigate = useNavigate()
  const { data: sessions } = useSessions()
  const offers = useEngineOffers()
  const openSessionId = useOpenSessionId()
  const attach = useComposerAttachRegistration()

  const [share, setShare] = React.useState<PendingShare | null>(null)
  const [busy, setBusy] = React.useState(false)
  const [failed, setFailed] = React.useState<{ count: number; target: Target; refs: DraftAttachment[] } | null>(null)
  const [thumbs, setThumbs] = React.useState<{ id: string; urls: (string | null)[] } | null>(null)
  const pulling = React.useRef(false)
  /** The share on screen, for `pull` (which must not re-create per render). */
  const shownId = React.useRef<string | null>(null)
  const busyRef = React.useRef(false)
  /** A nudge that came while a choice was being processed: pull once it is done. */
  const pullAfterChoice = React.useRef(false)
  /** Shares routed or cancelled on this page: never shown again, whatever the shell says. */
  const finished = React.useRef(new Set<string>())
  /** A share the user closed (X, backdrop, Escape): hidden until the next nudge or reload. */
  const dismissed = React.useRef<string | null>(null)
  const reads = React.useRef<{ id: string; files: Promise<(File | null)[]> } | null>(null)

  const show = React.useCallback((next: PendingShare | null) => {
    if ((next?.id ?? null) === shownId.current) return
    shownId.current = next?.id ?? null
    setShare(next)
    setFailed(null)
  }, [])

  /** Drop share `id` for good. A failed `finishShare` is retried by the next pull that still sees it. */
  const finish = React.useCallback((id: string) => {
    finished.current.add(id)
    show(null)
    void getNativeBridge()?.finishShare(id).catch((err: unknown) => console.warn('finishShare failed', err))
  }, [show])

  /** `nudged`: the shell said a share is ready (or the page loaded), which reopens a dismissed one. */
  const pull = React.useCallback(async (nudged: boolean) => {
    const bridge = getNativeBridge()
    if (!bridge) return
    if (nudged) dismissed.current = null
    if (busyRef.current) {
      if (nudged) pullAfterChoice.current = true
      return
    }
    if (pulling.current) return
    pulling.current = true
    try {
      const parsed = parseShare(await bridge.pendingShare())
      if (parsed === 'none') {
        show(null)
      } else if ('bad' in parsed) {
        console.warn('ignoring a malformed share')
        if (parsed.bad !== null) finish(parsed.bad)
      } else if (finished.current.has(parsed.id)) {
        finish(parsed.id)
      } else if (parsed.id !== dismissed.current) {
        show(parsed)
      }
    } catch (err) {
      console.warn('pendingShare failed', err)
    } finally {
      pulling.current = false
    }
  }, [show, finish])

  React.useEffect(() => { void pull(true) }, [pull, nudge])
  React.useEffect(() => {
    const onVisible = () => { if (document.visibilityState === 'visible') void pull(false) }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [pull])

  // Read the files as soon as the sheet shows: their thumbnails, and the bytes a choice uploads.
  React.useEffect(() => {
    const bridge = getNativeBridge()
    if (!share || !bridge) return
    let live = true
    const urls: string[] = []
    const files = Promise.all(share.files.map((meta, i) =>
      readSharedFile(bridge, share.id, i, meta).catch((err: unknown) => {
        console.warn('reading a shared file failed', err)
        return null
      })))
    reads.current = { id: share.id, files }
    void files.then((read) => {
      if (!live) return
      const shown = read.map((f) => (f && !/hei[cf]/.test(f.type) ? URL.createObjectURL(f) : null))
      shown.forEach((u) => { if (u) urls.push(u) })
      setThumbs({ id: share.id, urls: shown })
    })
    return () => {
      live = false
      urls.forEach((u) => URL.revokeObjectURL(u))
    }
  }, [share])

  const targets = React.useMemo(() => (sessions ?? [])
    .filter((s) => s.kind !== 'assistant' && !INACTIVE_SESSION_STATUSES.has(s.status)
      && !isPreSpawnStatus(s.status) && !isPendingSessionId(s.id))
    .map((s) => ({ s, urgent: needsYou(s), at: Date.parse(s.updatedAt ?? s.createdAt) || 0 }))
    .sort((a, b) => Number(b.urgent) - Number(a.urgent) || b.at - a.at)
    .map(({ s, urgent }) => ({ id: s.id, name: displayNameOf(s), needsYou: urgent, engine: s.engine })),
  [sessions])

  if (!share) return null

  const setBusyBoth = (v: boolean) => { busyRef.current = v; setBusy(v) }

  const route = (target: Target, refs: DraftAttachment[]) => {
    const text = share.text ?? ''
    try {
      if (target === 'new') {
        onShareToNewSession(text, refs)
      } else if (target.id === openSessionId && attach?.current) {
        toastRefused(attach.current.addShared(text, refs))
      } else {
        toastRefused(seedSessionDraft(target.id, text, refs))
        void navigate(sessionPath(target.id))
      }
    } catch (err) {
      console.warn('routing a share failed', err)
      return
    }
    finish(share.id)
  }

  const choose = async (target: Target) => {
    if (busyRef.current) return
    setBusyBoth(true)
    try {
      const engine = target === 'new' ? dispatchEngine(getPreferredEngine(), offers) : target.engine
      const read = reads.current?.id === share.id ? await reads.current.files : []
      const refs: DraftAttachment[] = []
      for (const file of read) {
        if (!file) continue
        const a = await uploadAttachmentFile(file, { engine })
        // The composer shows its chips from the server copy; this preview is not needed.
        if (a.previewUrl.startsWith('blob:')) URL.revokeObjectURL(a.previewUrl)
        if (!a.error && a.id) refs.push({ id: a.id, mime: a.mime, name: a.name })
      }
      const count = share.files.length - refs.length
      if (count > 0) setFailed({ count, target, refs })
      else route(target, refs)
    } finally {
      setBusyBoth(false)
      if (pullAfterChoice.current) {
        pullAfterChoice.current = false
        void pull(true)
      }
    }
  }

  const sheetTargets: ShareTarget[] = targets.map(({ id, name, needsYou: urgent }) => ({ id, name, needsYou: urgent }))
  const urls = thumbs?.id === share.id ? thumbs.urls : []
  return (
    <ShareSheet
      text={share.text}
      files={share.files.map((f, i) => ({ name: sharedFileName(f.name, f.mime, i), thumbUrl: urls[i] ?? null }))}
      targets={sheetTargets}
      busy={busy}
      failed={failed?.count ?? null}
      onNew={() => void choose('new')}
      onPick={(id) => {
        const t = targets.find((x) => x.id === id)
        if (t) void choose({ id: t.id, engine: t.engine })
      }}
      onContinue={() => { if (failed) route(failed.target, failed.refs) }}
      onCancel={() => { if (!busyRef.current) finish(share.id) }}
      onDismiss={() => {
        if (busyRef.current) return
        dismissed.current = share.id
        show(null)
      }}
    />
  )
}
