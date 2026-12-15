// Ported from plotroom@5166b52 frontend/src/spine/lanes/mainLane.ts; edits: ../../types → ../../types (path unchanged);
// summary names the worst repo's tip + CI verdict (server laneHealth.tipSha/tipCi) in the deploy banner's words,
// its open main-red issue when one holds the lane red (and whether the CI/CD Doctor escalated it), and the repo
// when more than one repo reports (#3733)
import type { DashboardState, LaneStatus } from '../../types';
import { ciLabel } from '@/lib/ciVerdict';

type LaneHealth = NonNullable<DashboardState['repos'][number]['laneHealth']>;

/** "cairnea/KinDash" → "KinDash": the lane strip has room for a name, not a slug. */
const shortRepo = (repo: string): string => repo.slice(repo.lastIndexOf('/') + 1);

/** What the culprit repo's tip is doing: its main-red issue, else its sha + CI verdict. */
function detail(h: LaneHealth): string | undefined {
  if (h.mainRedIssue) return `#${h.mainRedIssue} main-red${h.mainRedEscalated ? ' · escalated' : ''}`;
  if (h.tipSha && h.tipCi) return `${h.tipSha.slice(0, 7)} CI ${ciLabel(h.tipCi)}`;
  return undefined;
}

export function mainLane(repos: DashboardState['repos']): { status: LaneStatus; summary: string } {
  const health = repos.flatMap((r) => (r.laneHealth ? [{ repo: r.repo, h: r.laneHealth }] : []));
  const states = health.map(({ h }) => h.main);
  if (states.length === 0) return { status: 'blind', summary: 'no signal' };
  const worst: LaneStatus = states.includes('red') ? 'red'
    : states.includes('blind') ? 'blind' : states.includes('amber') ? 'amber'
    : states.includes('green') ? 'green' : 'idle';
  const word = { green: 'green', amber: 'watch', red: 'red', blind: 'no signal', idle: 'idle' }[worst];
  // Anything but green says which tip and what CI thinks of it, through the same
  // label map the deploy banner uses — "main · watch · 5c8056c CI pending" and the
  // banner's "CI pending" are then one fact in two places, not two opinions. With
  // several repos reporting, it also says WHICH repo's main that is.
  if (worst === 'green') return { status: worst, summary: word };
  const matching = health.filter(({ h }) => h.main === worst);
  const culprit = matching.find(({ h }) => detail(h)) ?? matching[0];
  const where = health.length > 1 && culprit ? shortRepo(culprit.repo) : undefined;
  const what = culprit && detail(culprit.h);
  const tail = [where, what].filter(Boolean).join(' ');
  return { status: worst, summary: tail ? `${word} · ${tail}` : word };
}
