import { useEffect } from 'react'
import { Bell } from 'lucide-react'
import { useOpenDrawer } from '@/shell/drawerParam'
import { registerBell, useUnseenSummary } from '@/shell/notifyStore'
import { NavItem } from './NavItem'

/**
 * The notification history's entry point: a `NavItem` whose badge is the unseen
 * count and whose attention dot lights only for an unseen error.
 *
 * Mounting it registers a bell (ref-counted — the phone renders one in `TopBar`
 * and one in the More sheet), which is how `notify` knows a history surface
 * exists to land in.
 */
export function NotificationsBell({ showLabel = false }: { showLabel?: boolean }) {
  const openDrawer = useOpenDrawer()
  const summary = useUnseenSummary()
  useEffect(() => registerBell(), [])
  return (
    <NavItem
      onClick={() => openDrawer('notifications')}
      icon={Bell}
      label="Notifications"
      showLabel={showLabel}
      count={summary.count}
      attention={summary.hasError}
    />
  )
}
