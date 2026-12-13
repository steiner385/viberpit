// `ConfigPanel` — essentials first, everything else folded under "Advanced (N)".
import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { Automation, ConfigField } from '@/api/automations'
import { ConfigPanel } from './ConfigPanel'

vi.mock('@/api/hooks', () => ({
  usePatchAutomation: () => ({ mutate: vi.fn() }),
  useGithubRepos: () => ({ data: [], isLoading: false }),
}))

function f(key: string, over: Partial<ConfigField> = {}): ConfigField {
  return { key, label: `Label ${key}`, type: 'int', default: 1, help: '', choices: null, ...over }
}

function automation(configSchema: ConfigField[]): Automation {
  return { id: 'x', name: 'X', configSchema, config: {} } as unknown as Automation
}

function renderPanel(schema: ConfigField[]) {
  return render(<MemoryRouter><ConfigPanel automation={automation(schema)} /></MemoryRouter>)
}

describe('ConfigPanel essentials', () => {
  it('shows essentials, then a collapsed Advanced with the exact remaining count', () => {
    renderPanel([
      f('a', { essential: true }), f('b'), f('c'), f('d', { deprecated: true }),
    ])
    expect(screen.getByText('Advanced (2)')).toBeInTheDocument()
    const details = screen.getByText('Advanced (2)').closest('details')!
    expect(details).not.toHaveAttribute('open')
    expect(details).toContainElement(screen.getByText('Label b'))
    expect(details).toContainElement(screen.getByText('Label c'))
    expect(details).not.toContainElement(screen.getByText('Label a'))
  })

  it('remembers the Advanced fold per engine across remounts', () => {
    localStorage.clear()
    const schema = [f('a', { essential: true }), f('b')]
    const first = renderPanel(schema)
    const details = screen.getByText('Advanced (1)').closest('details')!
    details.open = true
    fireEvent(details, new Event('toggle'))
    first.unmount()
    renderPanel(schema)
    expect(screen.getByText('Advanced (1)').closest('details')).toHaveAttribute('open')
    localStorage.clear()
  })

  it('never renders a deprecated field', () => {
    renderPanel([f('a', { essential: true }), f('d', { deprecated: true, essential: true })])
    expect(screen.queryByText('Label d')).toBeNull()
    expect(screen.queryByText(/Advanced/)).toBeNull()
  })

  it('renders flat, with no Advanced fold, when no field is flagged', () => {
    renderPanel([f('a'), f('b')])
    expect(screen.getByText('Label a')).toBeInTheDocument()
    expect(screen.getByText('Label b')).toBeInTheDocument()
    expect(screen.queryByText(/Advanced/)).toBeNull()
  })
})
