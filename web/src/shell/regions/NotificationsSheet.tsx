import { useEffect } from 'react'
import { CircleAlert, CircleCheck, Info, TriangleAlert, type LucideIcon } from 'lucide-react'
import { Button } from '@/ui/Button'
import { relTime } from '@/lib/relativeTime'
import {
  clearAll, markAllSeen, runAction, useNotifyEntries, type NotifyEntry, type NotifyKind,
} from '@/shell/notifyStore'

/**
 * The body of `?drawer=notifications` — the history that replaced always-visible
 * toasts. Like `HelpSheet` it is a body, not a sheet: `DrawerHost` owns the one
 * `Sheet`.
 *
 * Opening it, or an entry arriving while it is open, marks everything seen —
 * an open history is being looked at. A live `description` node renders as-is;
 * an entry rehydrated from storage has only `historyText`, and its action is
 * shown as plain text because the callback did not survive the reload.
 */

const KIND: Record<NotifyKind, { Icon: LucideIcon; tone: string }> = {
  success: { Icon: CircleCheck, tone: 'text-success' },
  info: { Icon: Info, tone: 'text-info' },
  warning: { Icon: TriangleAlert, tone: 'text-warning' },
  error: { Icon: CircleAlert, tone: 'text-danger' },
}

export function NotificationsSheet() {
  const entries = useNotifyEntries()
  useEffect(() => {
    markAllSeen()
  }, [entries])

  if (entries.length === 0) {
    return <p className="text-sm text-ink-muted">No notifications yet</p>
  }
  return (
    <div className="space-y-3">
      <div className="flex justify-end">
        <Button variant="ghost" size="sm" onClick={clearAll}>Clear all</Button>
      </div>
      <ul className="space-y-2">
        {entries.map((e) => <Row key={e.id} entry={e} />)}
      </ul>
    </div>
  )
}

function Row({ entry }: { entry: NotifyEntry }) {
  const { Icon, tone } = KIND[entry.kind]
  const body = entry.description ?? entry.historyText
  const label = entry.actionLabel ?? entry.action?.label
  return (
    <li className="flex gap-3 rounded-md border border-edge bg-surface p-3">
      <Icon size={16} aria-hidden="true" className={`mt-0.5 shrink-0 ${tone}`} />
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex items-baseline justify-between gap-2">
          <span className="text-sm font-medium text-ink">{entry.title}</span>
          <time
            dateTime={new Date(entry.at).toISOString()}
            className="shrink-0 text-xs text-ink-muted"
          >
            {relTime(new Date(entry.at).toISOString())}
          </time>
        </div>
        {body ? <div className="text-sm text-ink-muted break-words">{body}</div> : null}
        {entry.action ? (
          <Button
            variant="secondary"
            size="sm"
            disabled={entry.actionDone}
            onClick={() => { void runAction(entry.id) }}
          >
            {entry.actionDone ? 'Done' : entry.action.label}
          </Button>
        ) : label ? (
          <span className="text-xs text-ink-muted">{label}</span>
        ) : null}
      </div>
    </li>
  )
}
