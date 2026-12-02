// `ConfigInput` — the shared automation/policy field renderer. Covered here:
// an int field renders the schema's `min` on the number input, so the browser
// offers exactly the range the server enforces (`ConfigField.min` → 422).
import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import type { ConfigField } from '@/api/automations'
import { ConfigInput } from './ConfigInput'

const mockRepos = vi.hoisted(() => ({ data: [] as { nameWithOwner: string }[] }))
vi.mock('@/api/hooks', () => ({
  useGithubRepos: () => ({ data: mockRepos.data, isLoading: false }),
}))

function repoField(): ConfigField {
  return { key: 'enabled_repos', label: 'Repositories', type: 'repo-multiselect', default: [],
           help: '', choices: null }
}

function intField(over: Partial<ConfigField> = {}): ConfigField {
  return { key: 'cap', label: 'Max in flight', type: 'int', default: 1, help: '',
           choices: null, ...over }
}

function stringListField(over: Partial<ConfigField> = {}): ConfigField {
  return { key: 'skip_labels', label: 'Labels to skip', type: 'string-list', default: [],
           help: '', choices: null, ...over }
}

describe('ConfigInput', () => {
  it('renders an int field with the schema minimum', () => {
    render(<ConfigInput field={intField({ min: 0 })} value={2} onChange={vi.fn()} />)
    expect(screen.getByRole('spinbutton')).toHaveAttribute('min', '0')
  })

  it('leaves the input unbounded when the field declares no minimum', () => {
    render(<ConfigInput field={intField({ min: null })} value={2} onChange={vi.fn()} />)
    expect(screen.getByRole('spinbutton')).not.toHaveAttribute('min')
  })

  it('renders string-list values as removable chips', () => {
    const onChange = vi.fn()
    render(<ConfigInput field={stringListField()} value={['on-hold', 'renovate']} onChange={onChange} />)
    fireEvent.click(screen.getByRole('button', { name: 'Remove on-hold' }))
    expect(onChange).toHaveBeenCalledWith('skip_labels', ['renovate'])
  })

  it('commits a typed label as a new chip on Enter and clears the draft', () => {
    const onChange = vi.fn()
    render(<ConfigInput field={stringListField()} value={['renovate']} onChange={onChange} />)
    const textbox = screen.getByRole('textbox')
    fireEvent.change(textbox, { target: { value: 'on-hold' } })
    fireEvent.keyDown(textbox, { key: 'Enter' })
    expect(onChange).toHaveBeenCalledWith('skip_labels', ['renovate', 'on-hold'])
    expect((textbox as HTMLInputElement).value).toBe('')
  })

  it('ignores a duplicate label, case-insensitively', () => {
    const onChange = vi.fn()
    render(<ConfigInput field={stringListField()} value={['on-hold']} onChange={onChange} />)
    const textbox = screen.getByRole('textbox')
    fireEvent.change(textbox, { target: { value: 'On-Hold' } })
    fireEvent.keyDown(textbox, { key: 'Enter' })
    expect(onChange).not.toHaveBeenCalled()
  })

  it('pops the last chip on Backspace when the draft is empty', () => {
    const onChange = vi.fn()
    render(<ConfigInput field={stringListField()} value={['renovate', 'on-hold']} onChange={onChange} />)
    const textbox = screen.getByRole('textbox')
    fireEvent.keyDown(textbox, { key: 'Backspace' })
    expect(onChange).toHaveBeenCalledWith('skip_labels', ['renovate'])
  })

  describe('repo-multiselect', () => {
    it('lists repos alphabetically and Select all picks every one', () => {
      mockRepos.data = [{ nameWithOwner: 'o/zeta' }, { nameWithOwner: 'o/alpha' }]
      const onChange = vi.fn()
      render(<ConfigInput field={repoField()} value={[]} onChange={onChange} />)
      const labels = screen.getAllByRole('checkbox').map((c) => c.id)
      expect(labels).toEqual(['enabled_repos-o/alpha', 'enabled_repos-o/zeta'])
      fireEvent.click(screen.getByRole('button', { name: 'Select all' }))
      expect(onChange).toHaveBeenCalledWith('enabled_repos', ['o/alpha', 'o/zeta'])
    })

    it('Select none clears the selection', () => {
      mockRepos.data = [{ nameWithOwner: 'o/alpha' }]
      const onChange = vi.fn()
      render(<ConfigInput field={repoField()} value={['o/alpha']} onChange={onChange} />)
      fireEvent.click(screen.getByRole('button', { name: 'Select none' }))
      expect(onChange).toHaveBeenCalledWith('enabled_repos', [])
    })

    it('shows "All repos (N)" and the help text when nothing is selected', () => {
      mockRepos.data = [{ nameWithOwner: 'o/a' }, { nameWithOwner: 'o/b' }]
      render(<ConfigInput field={repoField()} value={[]} onChange={vi.fn()} />)
      expect(screen.getByText('All repos (2)')).toBeInTheDocument()
      expect(screen.getByText(/Leave empty to cover every managed repo/)).toBeInTheDocument()
    })

    it('flags a selected repo that no longer exists', () => {
      mockRepos.data = [{ nameWithOwner: 'o/a' }]
      render(<ConfigInput field={repoField()} value={['o/gone']} onChange={vi.fn()} />)
      expect(screen.getByText('o/gone')).toBeInTheDocument()
      expect(screen.getByText('not a managed repo / unavailable')).toBeInTheDocument()
      expect(screen.getByText('1 of 1 selected')).toBeInTheDocument()
    })

    it('lets the operator untick an invisible saved repo (ghostdriver case)', () => {
      mockRepos.data = [{ nameWithOwner: 'o/a' }]
      const onChange = vi.fn()
      render(<ConfigInput field={repoField()} value={['steiner385/ghostdriver-mcp']} onChange={onChange} />)
      fireEvent.click(screen.getByRole('checkbox', { name: 'steiner385/ghostdriver-mcp' }))
      expect(onChange).toHaveBeenCalledWith('enabled_repos', [])
    })

    it('Select none yields [] even when the saved value holds an unlisted repo', () => {
      mockRepos.data = []
      const onChange = vi.fn()
      render(<ConfigInput field={repoField()} value={['steiner385/ghostdriver-mcp', 'o/a']} onChange={onChange} />)
      fireEvent.click(screen.getByRole('button', { name: 'Select none' }))
      expect(onChange).toHaveBeenCalledWith('enabled_repos', [])
    })
  })
})
