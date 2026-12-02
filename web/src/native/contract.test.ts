import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { WEB_BRIDGE_VERSION } from './bridge'

const here = (f: string) => resolve(__dirname, f)
const contract = JSON.parse(readFileSync(resolve(__dirname, '../../../android/bridge-contract.json'), 'utf8')) as {
  version: number
  nativeMethods: Record<string, string[]>
  webMethods: Record<string, string[]>
}

describe('android/bridge-contract.json', () => {
  it('version matches WEB_BRIDGE_VERSION', () => expect(contract.version).toBe(WEB_BRIDGE_VERSION))

  it('every native method the web calls is declared', () => {
    const called = new Set<string>()
    for (const f of ['bridge.ts', 'useDeviceTokenHandshake.ts']) {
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

  it('registers exactly the contract web methods', () => {
    expect(Object.keys(contract.webMethods)).toEqual(['navigate'])
  })
})
