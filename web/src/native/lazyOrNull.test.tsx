import * as React from 'react'
import { describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { lazyOrNull } from './lazyOrNull'

describe('lazyOrNull', () => {
  it('renders nothing, warns, and leaves siblings intact when the import rejects', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const Broken = lazyOrNull(() => Promise.reject(new Error('ChunkLoadError')))
    render(<div>shell<React.Suspense fallback={null}><Broken /></React.Suspense></div>)
    await waitFor(() => expect(warn).toHaveBeenCalled())
    expect(screen.getByText('shell')).toBeTruthy()
    warn.mockRestore()
  })
  it('renders the component when the import succeeds', async () => {
    const Ok = lazyOrNull(() => Promise.resolve({ default: () => <span>ok</span> }))
    render(<React.Suspense fallback={null}><Ok /></React.Suspense>)
    expect(await screen.findByText('ok')).toBeTruthy()
  })
  it('passes props through to the loaded component', async () => {
    const Named = lazyOrNull<{ name: string }>(() => Promise.resolve({ default: ({ name }: { name: string }) => <span>{name}</span> }))
    render(<React.Suspense fallback={null}><Named name="hello" /></React.Suspense>)
    expect(await screen.findByText('hello')).toBeTruthy()
  })
})
