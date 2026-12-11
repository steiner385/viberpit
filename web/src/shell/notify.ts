import { toast } from 'sonner'
import type { ReactNode } from 'react'
import {
  isBellMounted,
  markSeen,
  runAction,
  upsertEntry,
  type NotifyAction,
  type NotifyKind,
} from './notifyStore'

export interface NotifyOptions {
  description?: ReactNode
  historyText?: string
  action?: NotifyAction
  id?: string
  pill?: boolean
}

export const PILL_DURATION_MS = 8000

let counter = 0
function newId(): string {
  return typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `notify-${Date.now()}-${++counter}`
}

/** Only errors, actionable notices and explicit `pill: true` interrupt with a pill. */
export function shouldPill(kind: NotifyKind, opts?: NotifyOptions): boolean {
  return kind === 'error' || !!opts?.action || !!opts?.pill
}

/** A failing action reports through `notify.error`, so it pills like any other failure. */
function guardAction(action: NotifyAction): NotifyAction {
  return {
    label: action.label,
    onClick: async () => {
      try {
        await action.onClick()
      } catch (err) {
        notify.error(`${action.label} failed`, {
          historyText: err instanceof Error ? err.message : String(err),
        })
      }
    },
  }
}

function emit(kind: NotifyKind, title: string, opts?: NotifyOptions): string {
  const id = opts?.id ?? newId()
  upsertEntry({
    id,
    kind,
    title,
    description: opts?.description,
    historyText: opts?.historyText,
    action: opts?.action && guardAction(opts.action),
  })
  if (shouldPill(kind, opts)) {
    const show = kind === 'info' ? toast : toast[kind]
    show(title, {
      id,
      // Without a bell there is no history surface, so an error must not vanish unread.
      duration: kind === 'error' && !isBellMounted() ? Infinity : PILL_DURATION_MS,
      closeButton: true,
      action: opts?.action
        ? { label: opts.action.label, onClick: () => void runAction(id) }
        : undefined,
      onDismiss: () => markSeen(id),
    })
  }
  return id
}

export const notify = Object.assign(
  (title: string, opts?: NotifyOptions) => emit('info', title, opts),
  {
    success: (t: string, o?: NotifyOptions) => emit('success', t, o),
    info: (t: string, o?: NotifyOptions) => emit('info', t, o),
    warning: (t: string, o?: NotifyOptions) => emit('warning', t, o),
    error: (t: string, o?: NotifyOptions) => emit('error', t, o),
  },
)
