import type { Automation } from '@/api/automations'

export const AUTOMATIONS: Automation[] = [
  {
    id: 'pr-doctor', name: 'PR doctor', description: 'Fixes failing PRs.', enabled: true, mode: 'auto',
    modes: ['off', 'propose', 'auto'], status: { text: '2 PRs failing', level: 'warn', counts: null },
    enginePolicy: 'claude_only', operatorTriggered: false,
    configSchema: [
      { key: 'auto_fix', label: 'Auto-fix', type: 'bool', default: true, help: 'Open fix sessions without asking.', choices: null },
      { key: 'enabled_repos', label: 'Repositories', type: 'repo-multiselect', default: [], help: '', choices: null },
    ],
    config: { auto_fix: true, enabled_repos: ['o/r'] }, schedule: null, lastActiveAt: '2026-09-11T10:00:00Z',
    actionableCount: 0,
    oversight: { job: { id: 'prs', label: 'Land PRs', promise: 'keep PRs green and mergeable; watch CI and deploys.' }, scope: 'Configured repositories', modeDescriptions: { auto: 'Repairs eligible PRs within configured permissions.' }, relationships: [{ kind: 'shares_work_with', targetId: 'backlog-runner', description: 'Receives implementation PRs when recovery coverage is available.' }] },
    activeSessions: 1, workClass: 'maintenance',
  },
  {
    id: 'backlog-runner', name: 'Backlog runner', description: 'Dispatches eligible issues.', enabled: true, mode: 'on',
    modes: ['off', 'on'], status: { text: 'Idle', level: 'idle', counts: null },
    enginePolicy: 'claude_only', operatorTriggered: false,
    configSchema: [
      { key: 'max_concurrent', label: 'Runner ceiling', type: 'int', default: 1, help: 'Most sessions the Backlog Runner may hold at once.', choices: null, surface: 'capacity' },
      { key: 'max_issues_per_pr', label: 'Max issues per PR', type: 'int', default: 1, help: '', choices: null },
    ],
    config: { max_concurrent: 5, max_issues_per_pr: 1 }, schedule: null,
    actionableCount: 2, lastActiveAt: null, activeSessions: 0, workClass: 'development',
  },
  {
    id: 'pm-classify', name: 'PM classify', description: 'Classifies issues on request.', enabled: false, mode: null,
    actionableCount: 0, modes: [], status: { text: 'Idle', level: 'idle', counts: null }, enginePolicy: 'claude_only', operatorTriggered: true,
    configSchema: [], config: {}, schedule: null, lastActiveAt: null, activeSessions: 0, workClass: 'maintenance',
  },
]
