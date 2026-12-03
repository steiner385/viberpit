import { useState } from 'react'
import { Smartphone } from 'lucide-react'
import { useNativeVoice } from './useNativeVoice'

export interface FollowSessionItemProps {
  sessionId: string
  title: string
  /** The host menu's item class, so this item looks like its siblings. */
  className: string
  /** Runs on selection, before the call (the host closes its menu). */
  onSelect: () => void
}

/** "Follow on this phone" / "Stop following" for the session menu; nothing when voice is unavailable. */
export function FollowSessionItem({ sessionId, title, className, onSelect }: FollowSessionItemProps) {
  const voice = useNativeVoice()
  if (!voice.available) return null
  const following = voice.followedId === sessionId
  return (
    <button
      type="button"
      role="menuitem"
      className={className}
      onClick={() => {
        onSelect()
        void (following ? voice.unfollow() : voice.follow(sessionId, title))
          .catch((err: unknown) => console.warn('follow on this phone failed', err))
      }}
    >
      <Smartphone size={16} aria-hidden="true" />
      {following ? 'Stop following' : 'Follow on this phone'}
    </button>
  )
}

/** Settings: start or stop the app's voice loop; nothing when voice is unavailable. */
export function VoiceModeButton() {
  const voice = useNativeVoice()
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  if (!voice.available) return null

  async function toggle() {
    setBusy(true)
    setFailed(false)
    try {
      await (voice.voiceOn ? voice.stop() : voice.start())
    } catch {
      // Refused, or the app opened its permission screen instead: nothing changed.
      setFailed(true)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex items-center justify-between gap-3">
      <div>
        <div className="text-sm font-medium">Voice mode</div>
        <div className="text-xs text-ink-muted">
          {failed
            ? 'Voice mode did not change. Check the app’s microphone and notification permissions.'
            : 'Reads out what needs you and listens for your answer.'}
        </div>
      </div>
      <button type="button" disabled={busy} onClick={() => { void toggle() }} className="text-sm underline">
        {voice.voiceOn ? 'Stop voice mode' : 'Start voice mode'}
      </button>
    </div>
  )
}
