import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import type { DevServer } from '@/api/types'
import { DevServers } from './DevServers'
import { DEV_SERVERS_COPY } from './devServersCopy'

function server(over: Partial<DevServer> = {}): DevServer {
  return {
    port: 5173, address: '127.0.0.1', bind: 'loopback', pid: 42, label: 'npm run dev',
    open: { kind: 'local-link', url: 'http://127.0.0.1:5173/' }, ...over,
  }
}

let windowOpen: ReturnType<typeof vi.fn>
beforeEach(() => {
  windowOpen = vi.fn(() => null)
  vi.stubGlobal('open', windowOpen)
})
afterEach(() => vi.unstubAllGlobals())

describe('DevServers', () => {
  it('lists each server with its label, port, title and the bind note for an all-address bind', async () => {
    render(<DevServers servers={[
      server({ title: 'Vite App' }),
      server({ port: 8080, bind: 'all', label: 'node vite --host', open: { kind: 'tailnet-link', url: 'http://100.1.2.3:8080/' } }),
    ]} />)
    expect(screen.getByText('npm run dev')).toBeInTheDocument()
    expect(screen.getByText(':5173')).toBeInTheDocument()
    expect(screen.getByText('Vite App')).toHaveAttribute('title', 'Vite App')
    expect(screen.getByText(':8080')).toBeInTheDocument()
    // The note is on the all-address server only.
    expect(screen.getAllByText(DEV_SERVERS_COPY.reachable)).toHaveLength(1)
    expect(screen.getByRole('heading', { name: 'Dev servers' })).toBeInTheDocument()
  })

  it('a bind to one specific address carries the reachable note too', () => {
    render(<DevServers servers={[
      server({ port: 5500, address: '100.1.2.3', bind: 'address', label: 'node vite --host 100.1.2.3', open: { kind: 'tailnet-link', url: 'http://100.1.2.3:5500/' } }),
    ]} />)
    expect(screen.getByText(':5500')).toBeInTheDocument()
    expect(screen.getAllByText(DEV_SERVERS_COPY.reachable)).toHaveLength(1)
  })

  it('renders an untrusted label and title as text, never markup (Review Focus 5)', () => {
    const evil = '<img src=x onerror="window.pwned=1">'
    const { container } = render(<DevServers servers={[server({ label: evil, title: `<b>${evil}</b>` })]} />)
    expect(screen.getByText(evil)).toBeInTheDocument()
    expect(container.querySelector('img, b')).toBeNull()
  })

  it('truncates a very long title, keeping it in the title attribute', () => {
    const long = 'T'.repeat(500)
    render(<DevServers servers={[server({ title: long })]} />)
    const el = screen.getByTitle(/^T+…$/)
    expect(el.textContent!.length).toBeLessThan(long.length)
    expect(el.getAttribute('title')!.length).toBeLessThan(long.length)
  })

  it.each([
    ['local-link', 'http://127.0.0.1:5173/'],
    ['tailnet-link', 'http://100.101.102.103:5173/'],
  ] as const)('a %s Open opens exactly the server-provided URL in a new tab', (kind, url) => {
    render(<DevServers servers={[server({ open: { kind, url } })]} />)
    fireEvent.click(screen.getByRole('button', { name: /open :5173/i }))
    expect(windowOpen).toHaveBeenCalledWith(url, '_blank', 'noopener,noreferrer')
  })

  it('never opens a link URL that is not http(s)', async () => {
    render(<DevServers servers={[server({ open: { kind: 'local-link', url: 'javascript:alert(1)' } })]} />)
    fireEvent.click(screen.getByRole('button', { name: /open :5173/i }))
    expect(windowOpen).not.toHaveBeenCalled()
    expect(await screen.findByRole('alert')).toHaveTextContent(DEV_SERVERS_COPY.badLink)
  })

  it("a server the viewer has no way to open says so, with no Open button", () => {
    render(<DevServers servers={[
      server({ open: { kind: 'none', reason: 'no_route' } }),
      server({ port: 8080, bind: 'all', open: { kind: 'tailnet-link', url: 'http://100.1.2.3:8080/' } }),
    ]} />)
    expect(screen.getByText(DEV_SERVERS_COPY.unavailable)).toBeInTheDocument()
    expect(DEV_SERVERS_COPY.unavailable).toBe('Not available from this device')
    expect(screen.queryByRole('button', { name: /open :5173/i })).toBeNull()
    expect(screen.getByRole('button', { name: /open :8080/i })).toBeInTheDocument()
  })

  it('shows the empty state when nothing is detected', () => {
    render(<DevServers servers={[]} />)
    expect(screen.getByText(DEV_SERVERS_COPY.empty)).toBeInTheDocument()
  })
})
