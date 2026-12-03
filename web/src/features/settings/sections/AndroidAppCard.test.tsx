import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { AndroidAppCard } from './AndroidAppCard'
import { appAccepts, connectLink, isLoopbackHost } from './connectLink'

const SCAN = "Scan with your phone's camera to add this server in the ViberPit Android app."
const LOOPBACK = 'Open Settings from the address your phone uses (your tailnet or public URL) to get a code.'
const REFUSED = "The ViberPit app can't use this address: it needs https://, or http:// to a Tailscale IP (100.64.0.0/10). Open Settings from such an address to get a code."

afterEach(() => {
  delete (window as { ViberPitAndroid?: unknown }).ViberPitAndroid
  Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
  vi.restoreAllMocks()
})

describe('connectLink', () => {
  it('encodes the origin as the one server parameter of the custom scheme', () => {
    expect(connectLink('https://x.ts.net')).toBe('viberpit://connect?server=https%3A%2F%2Fx.ts.net')
    expect(connectLink('http://100.64.0.1:8787')).toBe('viberpit://connect?server=http%3A%2F%2F100.64.0.1%3A8787')
    // `&` and `=` cannot smuggle a second parameter.
    expect(connectLink('https://a&server=b')).toBe('viberpit://connect?server=https%3A%2F%2Fa%26server%3Db')
  })
})

describe('isLoopbackHost', () => {
  it.each(['localhost', 'LOCALHOST', '127.0.0.1', '127.1.2.3', '::1', '[::1]'])('%s is loopback', (h) => {
    expect(isLoopbackHost(h)).toBe(true)
  })
  it.each(['x.ts.net', '100.64.0.1', '10.0.2.2', '127.0.0.1.nip.io', 'localhost.example', '1270.0.0.1'])('%s is not', (h) => {
    expect(isLoopbackHost(h)).toBe(false)
  })
})

describe('appAccepts (mirrors ServerUrl.normalize in the app)', () => {
  it.each(['https://x.ts.net', 'https://example.com:8443', 'http://100.64.0.0', 'http://100.127.255.255:8787', 'http://100.101.102.103'])(
    '%s is accepted', (o) => { expect(appAccepts(o)).toBe(true) })
  it.each(['http://x.ts.net', 'http://192.168.1.5:8787', 'http://100.63.255.255', 'http://100.128.0.0', 'http://100.064.0.1',
    'http://10.0.2.2:8787', 'ftp://x.ts.net'])('%s is refused', (o) => { expect(appAccepts(o)).toBe(false) })
})

describe('AndroidAppCard', () => {
  it('renders the QR of the connect link with the plain origin and a Copy button', async () => {
    const write = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: write }, configurable: true })
    render(<AndroidAppCard origin="https://x.ts.net" />)
    expect(screen.getByText(SCAN)).toBeInTheDocument()
    const qr = screen.getByRole('img', { name: 'QR code for https://x.ts.net' })
    expect(qr.tagName.toLowerCase()).toBe('svg')
    expect(qr.querySelector('path')?.getAttribute('d')).toMatch(/^M\d+ \d+h1v1h-1z/)
    expect(qr.getAttribute('data-link')).toBe(connectLink('https://x.ts.net'))
    expect(screen.getByText('https://x.ts.net')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    await vi.waitFor(() => expect(write).toHaveBeenCalledWith('https://x.ts.net'))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()
  })

  it('without the Clipboard API (an insecure address) the origin stays as selectable text, with no Copy', () => {
    render(<AndroidAppCard origin="http://100.64.0.1:8787" />)
    expect(screen.getByRole('img', { name: 'QR code for http://100.64.0.1:8787' })).toBeInTheDocument()
    expect(screen.getByText('http://100.64.0.1:8787')).toHaveClass('select-all')
    expect(screen.queryByRole('button', { name: 'Copy' })).toBeNull()
  })

  it('shows no code for a cleartext address the app would refuse', () => {
    render(<AndroidAppCard origin="http://192.168.1.5:8787" />)
    expect(screen.getByText(REFUSED)).toBeInTheDocument()
    expect(screen.queryByRole('img')).toBeNull()
    expect(screen.queryByText(SCAN)).toBeNull()
  })

  it('shows no code on a loopback address', () => {
    render(<AndroidAppCard origin="http://localhost:5173" />)
    expect(screen.getByText(LOOPBACK)).toBeInTheDocument()
    expect(screen.queryByRole('img')).toBeNull()
    expect(screen.queryByText(SCAN)).toBeNull()
  })

  it('defaults to the page origin', () => {
    // jsdom serves the tests from http://localhost:3000.
    render(<AndroidAppCard />)
    expect(screen.getByText(LOOPBACK)).toBeInTheDocument()
  })

  it('is hidden inside the Android app', () => {
    ;(window as { ViberPitAndroid?: unknown }).ViberPitAndroid = { postMessage() {} }
    const { container } = render(<AndroidAppCard origin="https://x.ts.net" />)
    expect(container).toBeEmptyDOMElement()
  })
})
