import { describe, expect, it } from 'vitest'
import { SANDBOX_ERROR_MESSAGES } from './sandboxCopy'

describe('SANDBOX_ERROR_MESSAGES — refusal codes shared with the prompt path', () => {
  it('maps ATTACHMENT_UNREACHABLE to the retry-by-hand sentence', () => {
    // The WS `promptRejected` reason (server/bridge/ws.py) and the 409 code from the
    // attachments-over-rpc push: the files will not appear on the host by themselves,
    // so the copy asks for a manual re-send, never an automatic retry.
    expect(SANDBOX_ERROR_MESSAGES.ATTACHMENT_UNREACHABLE)
      .toBe("An attachment could not reach the session's host — try sending again")
  })
})
