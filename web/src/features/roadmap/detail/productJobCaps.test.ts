import { describe, it, expect } from 'vitest'
import type { Job } from '@/api/automations'
import { capOptions, capRungs, wordForValue, JOB_CAPS } from './productJobCaps'

const BOARD = {
  id: 'board',
  engines: [
    { id: 'pm-sync', rungs: { off: 'Off', on: 'Watch' } },
    { id: 'needs-you-hygiene', rungs: { off: 'Off', dry_run: 'Watch', on: 'Act' } },
  ],
} as unknown as Job

describe('productJobCaps', () => {
  it('keeps work moving: off/propose/auto read Off/Suggest/Act', () => {
    expect(capOptions('dispatch', undefined)).toEqual([
      { value: 'off', word: 'Off' }, { value: 'propose', word: 'Suggest' }, { value: 'auto', word: 'Act' },
    ])
  })

  it('looks after sessions: off/on read Off/Follow fleet', () => {
    expect(capOptions('session_assistance', undefined)).toEqual([
      { value: 'off', word: 'Off' }, { value: 'on', word: 'Follow fleet' },
    ])
  })

  it('reads the board mapping from the served needs-you-hygiene engine, not a copy', () => {
    expect(capRungs('needs_you_automation', undefined)).toBeNull()
    expect(capRungs('needs_you_automation', [{ ...BOARD, engines: [] } as Job])).toBeNull()
    expect(capOptions('needs_you_automation', [BOARD])).toEqual([
      { value: 'off', word: 'Off' }, { value: 'dry_run', word: 'Watch' }, { value: 'on', word: 'Act' },
    ])
    // A different served ladder changes the words with no edit here.
    const moved = { ...BOARD, engines: [{ id: 'needs-you-hygiene', rungs: { off: 'Off', dry_run: 'Suggest', on: 'Act' } }] } as unknown as Job
    expect(wordForValue('needs_you_automation', 'dry_run', [moved])).toBe('Suggest')
  })

  it.each([
    ['dispatch', ['off', 'propose', 'auto']],
    ['session_assistance', ['off', 'on']],
    ['needs_you_automation', ['off', 'dry_run', 'on']],
  ] as const)('%s round-trips every stored value', (key, values) => {
    for (const value of values) {
      const word = wordForValue(key, value, [BOARD])
      expect(word).not.toBeNull()
      expect(capOptions(key, [BOARD]).find((o) => o.word === word)?.value).toBe(value)
    }
  })

  it('has the three caps in card order with the job labels', () => {
    expect(JOB_CAPS.map((c) => c.label)).toEqual(['Keep work moving', 'Look after sessions', 'Keep the board in sync'])
  })
})
