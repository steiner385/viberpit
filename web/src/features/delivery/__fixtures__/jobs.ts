import type { Job } from '@/api/automations'

/** Two jobs off `/api/automations/jobs`: one at its recommendation, one Custom. */
export const JOBS: Job[] = [
  {
    id: 'prs',
    label: 'Land PRs',
    promise: 'Keep PRs green and mergeable; watch CI and deploys.',
    rung: 'Act',
    available: ['Off', 'Watch', 'Suggest', 'Act'],
    custom: ['deploy-monitor'],
    heldBack: ['CI auto-repair waits for you'],
    engines: [
      {
        id: 'pr-doctor', name: 'PR doctor', mode: 'auto', rung: 'Act',
        recommendedMode: 'auto', recommendedRung: 'Act', custom: false,
        rungs: { off: 'Off', propose: 'Suggest', auto: 'Act' },
      },
      {
        id: 'cicd-doctor', name: 'CI/CD Doctor', mode: 'propose', rung: 'Watch',
        recommendedMode: 'propose', recommendedRung: 'Watch', custom: false,
        rungs: { off: 'Off', propose: 'Watch', correct: 'Act' },
      },
      {
        // Two modes on one rung: `file` (recommended) and `watch` are both Watch.
        id: 'deploy-monitor', name: 'Deploy monitor', mode: 'watch', rung: 'Watch',
        recommendedMode: 'file', recommendedRung: 'Watch', custom: true,
        rungs: { off: 'Off', watch: 'Watch', file: 'Watch' },
      },
    ],
    lastAction: { text: 'rebased #3731', at: '2026-12-11T11:56:00Z', automationId: 'pr-doctor' },
    needsYou: 3,
    autoDispatchProducts: null,
  },
  {
    id: 'problems',
    label: 'Report problems',
    promise: 'File what breaks so nothing is lost.',
    rung: 'Watch',
    available: ['Off', 'Watch'],
    custom: [],
    heldBack: [],
    engines: [
      {
        id: 'error-triage', name: 'Error triage', mode: 'file', rung: 'Watch',
        recommendedMode: 'file', recommendedRung: 'Watch', custom: false,
        rungs: { off: 'Off', file: 'Watch' },
      },
    ],
    lastAction: null,
    needsYou: 0,
    autoDispatchProducts: null,
  },
]
