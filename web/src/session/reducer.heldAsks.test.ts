// @vitest-environment node
/**
 * A pending ask must stay answerable through a re-attach. The replay rebuilds the
 * transcript WITHOUT the live ask (it is re-sent as its own frame after
 * replayComplete), so between the two the card used to unmount: typing was lost and
 * the remounted card focused its first option, where the next Space answered it.
 */
import { describe, it, expect } from 'vitest'
import { transcriptReducer, initialTranscript, type TranscriptState } from './reducer'
import { selectAskTurns } from './reducer'
import { selectVisibleTurns } from './selectors'

type Action = Parameters<typeof transcriptReducer>[1]
const run = (events: unknown[], from: TranscriptState = initialTranscript) =>
  events.reduce<TranscriptState>((s, e) => transcriptReducer(s, e as Action), from)

const question = (id: string) => ({
  type: 'question', questionId: id, turnId: 't1', header: id, question: '?',
  options: [{ label: 'A' }], multiSelect: false,
})
const permission = {
  type: 'permissionRequest', permId: 'p1', turnId: 't1', tool: 'Bash', toolKind: 'bash', input: {},
}
const heal = [{ type: 'replayReset' }, { type: 'turnStart', turnId: 't1' }, { type: 'replayComplete' }]

/** Ids of the asks the pinned panels would show: the questions of the LAST turn that
 *  has live ones (PendingQuestionPanel), then the first permission (PendingPermissionPanel). */
const asks = (s: TranscriptState) => {
  const turns = selectAskTurns(selectVisibleTurns(s), s.heldAsks)
  const groups = turns.map((t) => t.blocks.flatMap((b) => (b.kind === 'question' && b.live ? [b.questionId] : [])))
  const questions = groups.filter((g) => g.length > 0).at(-1) ?? []
  const perm = turns.flatMap((t) => t.blocks).find((b) => b.kind === 'permission')
  return [...questions, ...(perm?.kind === 'permission' ? [perm.permId] : [])]
}

describe('asks held across a replay', () => {
  it('never drops a pending question at any step of a re-attach', () => {
    let s = run([{ type: 'replayComplete' }, question('q1')])
    for (const e of [...heal, question('q1')]) {
      s = run([e], s)
      expect(asks(s), (e as { type: string }).type).toEqual(['q1'])
    }
  })

  it('keeps a group whole while its questions are re-sent one at a time', () => {
    let s = run([{ type: 'replayComplete' }, question('q1'), question('q2')])
    for (const e of [...heal, question('q1'), question('q2')]) {
      s = run([e], s)
      expect(asks(s)).toEqual(['q1', 'q2'])
    }
  })

  it('never drops a pending permission', () => {
    let s = run([{ type: 'replayComplete' }, permission])
    for (const e of [...heal, permission]) {
      s = run([e], s)
      expect(asks(s)).toEqual(['p1'])
    }
  })

  it('survives a second reset landing before the ask is re-sent', () => {
    const s = run([{ type: 'replayComplete' }, question('q1'), ...heal, ...heal])
    expect(asks(s)).toEqual(['q1'])
  })

  it.each([
    ['questionResolved', question('q1'), { type: 'questionResolved', questionId: 'q1', selected: ['A'] }],
    ['_resolveQuestion', question('q1'), { type: '_resolveQuestion', questionId: 'q1', selected: ['A'] }],
    ['permissionResolved', permission, { type: 'permissionResolved', permId: 'p1' }],
    ['_resolvePermission', permission, { type: '_resolvePermission', permId: 'p1', decision: 'allow' }],
    ['_releaseHeldAsks', question('q1'), { type: '_releaseHeldAsks' }],
  ])('%s ends the hold', (_name, ask, end) => {
    const held = run([{ type: 'replayComplete' }, ask, ...heal])
    expect(asks(held)).toHaveLength(1)
    expect(asks(run([end], held))).toEqual([])
  })

  it('does not bring back an ask resolved during the replay', () => {
    const s = run([
      { type: 'replayComplete' }, question('q1'), { type: 'replayReset' },
      { type: 'questionResolved', questionId: 'q1', selected: ['A'] }, { type: 'replayComplete' },
    ])
    expect(asks(s)).toEqual([])
  })

  it('still leaves the decision notice when a held permission is answered', () => {
    const s = run([
      { type: 'replayComplete' }, permission, ...heal,
      { type: '_resolvePermission', permId: 'p1', decision: 'allow' },
    ])
    expect(s.turns.flatMap((t) => t.blocks).some((b) => b.kind === 'notice')).toBe(true)
  })
})
