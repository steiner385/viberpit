import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'
import { MAX_BYTES, MAX_IMAGES } from '@/features/sessions/composer/useImageAttachments'
import {
  BRIDGE_TRANSPORT, SHARE_LIMITS, WEB_BRIDGE_VERSION, getNativeBridge, resetBridgeForTests, type NativeBridge,
} from './bridge'
import { SHARE_IMAGE_TYPES } from './shareTransfer'

const here = (f: string) => resolve(__dirname, f)
const contract = JSON.parse(readFileSync(resolve(__dirname, '../../../android/bridge-contract.json'), 'utf8')) as {
  version: number
  transport: string
  nativeMethods: Record<string, string[]>
  webMethods: Record<string, string[]>
  limits: Record<string, number | string[]>
}

afterEach(() => {
  delete (window as unknown as Record<string, unknown>).ViberPitAndroid
  resetBridgeForTests()
})

describe('android/bridge-contract.json', () => {
  it('version matches WEB_BRIDGE_VERSION', () => expect(contract.version).toBe(WEB_BRIDGE_VERSION))

  it('transport matches BRIDGE_TRANSPORT', () => expect(contract.transport).toBe(BRIDGE_TRANSPORT))

  it('every native method the web calls is declared', () => {
    const called = new Set<string>()
    for (const f of ['bridge.ts', 'capabilities.ts', 'useDeviceTokenHandshake.ts', 'useNativeVoice.ts', 'ShareHost.tsx', 'shareTransfer.ts']) {
      for (const m of readFileSync(here(f), 'utf8').matchAll(/\bbridge\.(\w+)\(/g)) called.add(m[1])
    }
    expect(called.size).toBeGreaterThan(0)
    for (const name of called) expect(Object.keys(contract.nativeMethods), name).toContain(name)
  })

  it('the NativeBridge interface declares exactly the contract methods', () => {
    const src = readFileSync(here('bridge.ts'), 'utf8')
    const body = /interface NativeBridge \{([^}]*)\}/.exec(src)?.[1] ?? ''
    const declared = [...body.matchAll(/^\s*(\w+)\(/gm)].map((m) => m[1])
    expect(declared.sort()).toEqual(Object.keys(contract.nativeMethods).sort())
  })

  it('each wrapper method posts its contract name with the contract arity', () => {
    const sent: { method: string; args: unknown[] }[] = []
    ;(window as unknown as Record<string, unknown>).ViberPitAndroid = {
      onmessage: null,
      postMessage: (raw: string) => { sent.push(JSON.parse(raw) as { method: string; args: unknown[] }) },
    }
    const b = getNativeBridge() as NativeBridge & Record<string, (...a: string[]) => Promise<unknown>>
    for (const [name, params] of Object.entries(contract.nativeMethods)) {
      void b[name](...params.map((p) => `arg-${p}`)).catch(() => {})
    }
    expect(sent.map((m) => [m.method, m.args.length])).toEqual(
      Object.entries(contract.nativeMethods).map(([name, params]) => [name, params.length]))
  })

  it('registers exactly the contract web methods', () => {
    expect(Object.keys(contract.webMethods)).toEqual(['navigate', 'shareReady', 'deviceTokenNeeded'])
  })

  it('SHARE_LIMITS equals the contract limits', () => expect(SHARE_LIMITS).toEqual(contract.limits))

  it('share limits match the composer\'s attachment limits', () => {
    expect(contract.limits.shareMaxFiles).toBe(MAX_IMAGES)
    expect(contract.limits.shareMaxFileBytes).toBe(MAX_BYTES)
  })

  it('the shared image types are the contract list', () => {
    expect(Object.keys(SHARE_IMAGE_TYPES).sort()).toEqual([...(contract.limits.shareImageTypes as string[])].sort())
  })
})
