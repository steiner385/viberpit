import { describe, it, expect } from 'vitest'
import { SETTINGS_DEFS, SETTINGS_BY_ID, sectionsInGroup } from './settingsDefs'
import {
  SETTINGS_GROUPS, SETTINGS_META, DEFAULT_SETTINGS_SECTION, isSettingsSectionId,
} from './settingsMeta'
import { readLastSection, writeLastSection, LAST_SECTION_KEY } from './lastSection'

describe('settingsDefs', () => {
  it('has 27 sections in 5 groups, ids unique and URL-safe, every def described', () => {
    expect(SETTINGS_DEFS).toHaveLength(27)
    expect(SETTINGS_GROUPS.map((g) => g.id)).toEqual(['workspace', 'sessions', 'capacity', 'claude', 'about'])
    const ids = SETTINGS_DEFS.map((d) => d.id)
    expect(new Set(ids).size).toBe(ids.length)
    for (const d of SETTINGS_DEFS) {
      expect(d.id).toMatch(/^[a-z]+(-[a-z]+)*$/)
      expect(d.description.length).toBeGreaterThan(10)
      expect(SETTINGS_GROUPS.some((g) => g.id === d.group)).toBe(true)
    }
  })

  it('keeps every legacy section id so old links resolve (spec §5)', () => {
    for (const legacy of ['general', 'accounts', 'notifications', 'hooks', 'plugins', 'skills', 'commands', 'mcp', 'presets', 'templates', 'profiles', 'snapshots', 'fleet']) {
      expect(isSettingsSectionId(legacy)).toBe(true)
    }
    expect(isSettingsSectionId('')).toBe(false)
    // R1/task 6: the Automations section is retired — its controls (enable
    // switch, mode select, config form, schedule editor) moved to the Delivery
    // detail at `/delivery`, so `automation` is no longer a section id at all.
    expect(isSettingsSectionId('automation')).toBe(false)
    expect(DEFAULT_SETTINGS_SECTION).toBe('general')
  })

  it('ownsChassis marks exactly the sections that mount their own chassis', () => {
    // The flag is what `SettingsPage` branches on, so it is also the list of
    // sections NOT wrapped in `HostedSection`. PRs 5b–5e each add an id here in
    // the same change that migrates the section. `deploy` was born with it.
    expect(SETTINGS_DEFS.filter((d) => d.ownsChassis).map((d) => d.id))
      .toEqual(['general', 'appearance', 'notifications', 'channels', 'rules', 'sessions', 'capacity', 'deploy', 'about'])
  })

  it('a def never has both ownsChassis and readout (the slot is HostedSection’s)', () => {
    expect(SETTINGS_DEFS.filter((d) => d.ownsChassis && d.readout)).toEqual([])
  })

  it('groups sections in nav order; Accounts carries the attention badge', () => {
    expect(sectionsInGroup('workspace').map((d) => d.id)).toEqual(['general', 'appearance', 'notifications', 'channels', 'rules', 'displays', 'security'])
    expect(sectionsInGroup('sessions').map((d) => d.id)).toEqual(['sessions', 'browser', 'presets', 'templates', 'profiles', 'always-allow'])
    expect(sectionsInGroup('capacity').map((d) => d.id)).toEqual(['capacity', 'fleet', 'accounts'])
    expect(sectionsInGroup('about').map((d) => d.id)).toEqual(['deploy', 'about'])
    // D-13: the user memory file sits first in Claude config — the one edited most.
    expect(sectionsInGroup('claude').map((d) => d.id)).toEqual(['memory', 'output-styles', 'plugins', 'skills', 'commands', 'mcp', 'account-parity', 'hooks', 'snapshots'])
    expect(SETTINGS_BY_ID.accounts.badge).toBe('accountsAttention')
    expect(SETTINGS_BY_ID.appearance.scope).toBe('browser')
    expect(SETTINGS_BY_ID.about.scope).toBe('none')
    expect(SETTINGS_BY_ID.capacity.scope).toBe('server')
    expect(SETTINGS_BY_ID.fleet.readout).toBe('hosts')
    expect(SETTINGS_BY_ID.accounts.readout).toBe('accounts')
    expect(SETTINGS_BY_ID.capacity.readout).toBeUndefined()
  })

  // Settings › Deploy is the phone's only deploy surface, since
  // `shell/useAppBanners` gives the deploy banner `hideOn: ['phone']`. Its badge
  // is what makes it findable there, so the pairing is pinned rather than left
  // to whoever edits the registry next.
  it('Deploy carries the pending-count badge that stands in for the hidden banner', () => {
    expect(SETTINGS_BY_ID.deploy.badge).toBe('deployPending')
    expect(SETTINGS_BY_ID.deploy.scope).toBe('server')
  })
})

describe('settingsMeta — the one source of section metadata (D-10)', () => {
  it('every def IS its meta row plus page fields: same ids, same order, same metadata', () => {
    expect(SETTINGS_DEFS.map((d) => d.id)).toEqual(SETTINGS_META.map((m) => m.id))
    SETTINGS_META.forEach((m, i) => {
      const d = SETTINGS_DEFS[i]
      expect(d.component, `${m.id} has a component`).toBeDefined()
      expect(d.icon, `${m.id} has an icon`).toBeDefined()
      for (const key of ['group', 'label', 'description', 'keywords'] as const) {
        expect(d[key], `${m.id}.${key}`).toBe(m[key])
      }
    })
  })

  it('the metadata module imports no section component (the palette chunk stays light)', async () => {
    const { readFileSync } = await import('node:fs')
    const { join } = await import('node:path')
    const src = readFileSync(join(__dirname, 'settingsMeta.ts'), 'utf8')
    const imports = [...src.matchAll(/from '([^']+)'/g)].map((m) => m[1])
    // Not even the icons (D-10 bundle ruling): they are page fields.
    expect(imports).toEqual([])
  })
})

describe('lastSection', () => {
  it('round-trips a valid id and ignores garbage', () => {
    expect(readLastSection()).toBeNull()
    writeLastSection('fleet')
    expect(readLastSection()).toBe('fleet')
    localStorage.setItem(LAST_SECTION_KEY, 'nope')
    expect(readLastSection()).toBeNull()
  })
})
