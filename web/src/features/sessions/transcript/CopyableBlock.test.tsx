import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { notify } from '@/shell/notify'
import { CopyableBlock } from './CopyableBlock'
import { BashResult } from './BashResult'
import { GenericResult } from './GenericResult'
import { MarkdownDoc } from './MarkdownDoc'

vi.mock('@/shell/notify', async () => (await import('@/test/mockNotify')).notifyModuleMock())

describe('CopyableBlock', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } })
  })

  it('copies its text and flips the button to Copied', async () => {
    render(<CopyableBlock text="npm run test"><pre>npm run test</pre></CopyableBlock>)
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('npm run test')
    await waitFor(() => expect(screen.getByRole('button', { name: 'Copied' })).toBeInTheDocument())
    expect(document.querySelector('[aria-live="polite"]')).toHaveTextContent('Copied')
  })

  it('says so when the copy fails, without claiming Copied', async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockRejectedValue(new Error('denied')) } })
    // jsdom has no execCommand, so the legacy fallback fails too.
    document.execCommand = vi.fn().mockReturnValue(false)
    render(<CopyableBlock text="x"><pre>x</pre></CopyableBlock>)
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    await waitFor(() => expect(notify.error).toHaveBeenCalledWith("Couldn't copy"))
    expect(screen.getByRole('button', { name: 'Copy' })).toBeInTheDocument()
  })

  it('sits outside the scrolling block so it never scrolls away with the text', () => {
    render(<CopyableBlock text="x"><pre data-testid="block">x</pre></CopyableBlock>)
    expect(screen.getByTestId('block')).not.toContainElement(screen.getByRole('button', { name: 'Copy' }))
  })
})

describe('copy buttons on transcript blocks', () => {
  beforeEach(() => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } })
  })

  it('copies a fenced code block as its source, without the highlight markup or closing newline', () => {
    render(<MarkdownDoc>{'Run:\n\n```bash\nexport A=1\necho "$A"\n```'}</MarkdownDoc>)
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('export A=1\necho "$A"')
  })

  it('gives every fenced block its own button, and none to inline code', () => {
    render(<MarkdownDoc>{'`inline`\n\n```\none\n```\n\n```\ntwo\n```'}</MarkdownDoc>)
    const buttons = screen.getAllByRole('button', { name: 'Copy' })
    expect(buttons).toHaveLength(2)
    fireEvent.click(buttons[1])
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('two')
  })

  it('copies a command output block', () => {
    render(<BashResult payload={{ stdout: 'line 1\nline 2' }} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('line 1\nline 2')
  })

  it('copies a generic tool result block', () => {
    render(<GenericResult payload={{ content: 'some log output' }} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('some log output')
  })
})
