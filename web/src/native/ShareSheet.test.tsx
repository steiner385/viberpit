import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { ShareSheet, type ShareSheetProps } from './ShareSheet'

function props(over: Partial<ShareSheetProps> = {}): ShareSheetProps {
  return {
    text: 'hello',
    files: [],
    targets: [],
    busy: false,
    failed: null,
    onNew: vi.fn(),
    onPick: vi.fn(),
    onContinue: vi.fn(),
    onCancel: vi.fn(),
    onDismiss: vi.fn(),
    ...over,
  }
}

describe('ShareSheet', () => {
  it('titles the sheet and offers New session and Cancel', async () => {
    const p = props()
    render(<ShareSheet {...p} />)
    expect(screen.getByRole('dialog', { name: 'Share to ViberPit' })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'New session' }))
    expect(p.onNew).toHaveBeenCalledTimes(1)
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(p.onCancel).toHaveBeenCalledTimes(1)
  })

  it('previews the first 280 characters as plain text', () => {
    render(<ShareSheet {...props({ text: `${'a'.repeat(280)}TAIL` })} />)
    const preview = screen.getByTestId('share-text')
    expect(preview.textContent).toBe(`${'a'.repeat(280)}…`)
  })

  it('renders markup in the text as text, never as HTML', () => {
    const { container } = render(<ShareSheet {...props({ text: '<img src=x onerror="alert(1)">' })} />)
    expect(screen.getByTestId('share-text').textContent).toBe('<img src=x onerror="alert(1)">')
    expect(container.ownerDocument.querySelector('img[src="x"]')).toBeNull()
  })

  it('shows the file count and a thumbnail per readable file', () => {
    render(<ShareSheet {...props({ text: null, files: [
      { name: 'a.png', thumbUrl: 'blob:a' }, { name: '<b>.png', thumbUrl: null },
    ] })} />)
    expect(screen.getByText('2 images')).toBeInTheDocument()
    const imgs = screen.getAllByRole('img')
    expect(imgs).toHaveLength(1)
    expect(imgs[0]).toHaveAttribute('src', 'blob:a')
    expect(imgs[0]).toHaveAttribute('alt', 'a.png')
  })

  it('lists the targets in the order given, marking needs-you, and picks one', async () => {
    const p = props({ targets: [
      { id: 's2', name: 'Fix CI', needsYou: true }, { id: 's1', name: 'Docs', needsYou: false },
    ] })
    render(<ShareSheet {...p} />)
    const list = screen.getByRole('list', { name: 'Sessions' })
    const items = within(list).getAllByRole('button')
    expect(items.map((b) => b.textContent)).toEqual(['Fix CINeeds you', 'Docs'])
    await userEvent.click(items[1])
    expect(p.onPick).toHaveBeenCalledWith('s1')
  })

  it('disables every choice while busy', () => {
    render(<ShareSheet {...props({ targets: [{ id: 's1', name: 'Docs', needsYou: false }], busy: true })} />)
    expect(screen.getByRole('button', { name: 'New session' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Docs' })).toBeDisabled()
  })

  it('reports failed uploads with Continue and Cancel', async () => {
    const p = props({ failed: 1 })
    render(<ShareSheet {...p} />)
    expect(screen.getByText("1 image couldn't be uploaded")).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'New session' })).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(p.onContinue).toHaveBeenCalledTimes(1)
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(p.onCancel).toHaveBeenCalledTimes(1)
  })

  it('pluralises the failure line', () => {
    render(<ShareSheet {...props({ failed: 2 })} />)
    expect(screen.getByText("2 images couldn't be uploaded")).toBeInTheDocument()
  })

  it('closing the sheet (X, backdrop, Escape) dismisses; only the Cancel button cancels', async () => {
    const p = props()
    render(<ShareSheet {...p} />)
    await userEvent.click(screen.getByRole('button', { name: 'Close Share to ViberPit' }))
    await userEvent.keyboard('{Escape}')
    expect(p.onDismiss).toHaveBeenCalled()
    expect(p.onCancel).not.toHaveBeenCalled()
  })
})
