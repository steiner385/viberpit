// @vitest-environment node
// web/src/ws/client.attention.test.ts
//
// Android Plan 3: the server publishes `attention` frames (and, for the device feed,
// projected `statusSnapshot` frames) on the lifecycle bus. The SPA has no use for
// them: they must fall through `_handleInbound`'s default branch silently — reaching
// no listener, logging nothing, throwing nothing.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { SessionSocket } from './client'
import { clientLogger } from '../obs/logger'

function makeSocket() {
  const socket = new SessionSocket('/ws')
  const s = socket as unknown as {
    _activeSessionId: string | null
    _send: (m: object) => boolean
    _emit: (...a: unknown[]) => void
    _onRawMessage: (data: string) => void
  }
  s._activeSessionId = 's1'
  s._send = () => true
  return { s, socket }
}

const FRAMES: Record<string, object> = {
  attention: {
    type: 'attention', kind: 'permission_needed', permId: 'p1', sessionId: 's1',
    tool: 'Bash', dangerous: true, tag: 'perm:p1', title: 'ViberPit — permission needed',
    body: 'my-session: wants to use Bash', url: '/session/s1',
  },
  attentionClear: { type: 'attention', kind: 'clear', tag: 'perm:p1' },
  statusSnapshot: {
    type: 'statusSnapshot', sessions: [{ sessionId: 's1', name: 'my-session', phase: 'working' }],
  },
}

describe('SessionSocket ignores device-feed frames', () => {
  beforeEach(() => { vi.restoreAllMocks() })
  afterEach(() => vi.restoreAllMocks())

  for (const [name, frame] of Object.entries(FRAMES)) {
    it(`a ${name} frame reaches no listener and does not throw`, () => {
      const warn = vi.spyOn(clientLogger, 'warn').mockImplementation(() => {})
      const error = vi.spyOn(clientLogger, 'error').mockImplementation(() => {})
      const { s, socket } = makeSocket()
      const emit = vi.spyOn(s, '_emit')
      const heard = vi.fn()
      socket.on('sessionEvent', heard)
      socket.on('status', heard)
      expect(() => s._onRawMessage(JSON.stringify(frame))).not.toThrow()
      expect(emit).not.toHaveBeenCalled()
      expect(heard).not.toHaveBeenCalled()
      expect(warn).not.toHaveBeenCalled()
      expect(error).not.toHaveBeenCalled()
    })
  }
})
