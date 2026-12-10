// Ported from plotroom@5166b52 frontend/src/__tests__/CheckGantt.test.tsx; edits: import repointing (../CheckGantt, ../types)
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { CheckGantt, ganttScale } from '../CheckGantt';
import type { CheckView } from '@/pipeline/types';

const check = (over: Partial<CheckView>): CheckView => ({
  name: 'fast-checks / ESLint', status: 'COMPLETED', conclusion: 'SUCCESS', isRequired: true, workflowName: null,
  elapsedSeconds: 180, expectedSeconds: 200, url: 'https://x/run1',
  expectedLowSeconds: null, expectedHighSeconds: null,
  waitKind: null, blockedOn: null, waitingSeconds: null, expectedRunnerWaitSeconds: null, flakeRatePct: null, likelyFlake: false,
  ...over,
});

describe('ganttScale', () => {
  it('is the max over the panel of max(elapsed, expected)', () => {
    expect(ganttScale([
      check({ elapsedSeconds: 180, expectedSeconds: 200 }),
      check({ elapsedSeconds: 240, expectedSeconds: 540 }), // longest: expected 540
      check({ elapsedSeconds: 300, expectedSeconds: null }),
    ])).toBe(540);
  });

  it('uses elapsed when it exceeds expected (overdue check defines the scale)', () => {
    expect(ganttScale([check({ elapsedSeconds: 3900, expectedSeconds: 600 })])).toBe(3900);
  });

  it('falls back to 60 when no check has any duration', () => {
    expect(ganttScale([check({ elapsedSeconds: null, expectedSeconds: null })])).toBe(60);
    expect(ganttScale([])).toBe(60);
  });

  it('includes expectedHighSeconds (p90) in the panel scale', () => {
    expect(ganttScale([
      check({ elapsedSeconds: 100, expectedSeconds: 200, expectedLowSeconds: 50, expectedHighSeconds: 900 }),
    ])).toBe(900);
    // high below elapsed/expected does not shrink the scale
    expect(ganttScale([
      check({ elapsedSeconds: 400, expectedSeconds: 300, expectedLowSeconds: 100, expectedHighSeconds: 350 }),
    ])).toBe(400);
  });
});

describe('CheckGantt — duration bound band (p10–p90)', () => {
  it('renders a range band from low/scale to high/scale when both bounds are present', () => {
    // long row pins the scale at 600; banded row: low 120 → 20%, high 480 → 80%
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'long', elapsedSeconds: 600, expectedSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
      check({ name: 'banded', elapsedSeconds: 240, expectedSeconds: 300,
        expectedLowSeconds: 120, expectedHighSeconds: 480, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    const rows = container.querySelectorAll('.g-row');
    expect(rows[0]!.querySelector('.band')).toBeNull();
    const band = rows[1]!.querySelector('.band') as HTMLElement;
    expect(band).not.toBeNull();
    expect(band.style.left).toBe('20%');
    expect(band.style.width).toBe('60%');
  });

  it('clamps the band at 100% when high defines the scale', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'banded', elapsedSeconds: 240, expectedSeconds: 300,
        expectedLowSeconds: 120, expectedHighSeconds: 480, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    // scale = max(240, 300, 480) = 480 → band 25%..100%
    const band = container.querySelector('.band') as HTMLElement;
    expect(band.style.left).toBe('25%');
    expect(band.style.width).toBe('75%');
  });

  it('keeps the p50 tick alongside the band', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'banded', elapsedSeconds: 240, expectedSeconds: 300,
        expectedLowSeconds: 120, expectedHighSeconds: 480, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    expect(container.querySelector('.exp')).not.toBeNull();
    expect(container.querySelector('.band')).not.toBeNull();
  });

  it('renders the band behind the elapsed fill (band precedes the fill in DOM order)', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'banded', elapsedSeconds: 240, expectedSeconds: 300,
        expectedLowSeconds: 120, expectedHighSeconds: 480, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    const bar = container.querySelector('.g-bar')!;
    const children = Array.from(bar.children);
    expect(children.findIndex((el) => el.classList.contains('band')))
      .toBeLessThan(children.findIndex((el) => el.tagName === 'I'));
  });

  it('adds a tooltip with p50 and the p10–p90 bounds on the bar', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'banded', elapsedSeconds: 240, expectedSeconds: 300,
        expectedLowSeconds: 120, expectedHighSeconds: 480, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    const bar = container.querySelector('.g-bar') as HTMLElement;
    expect(bar.title).toBe('expected ~5m (p10 2m – p90 8m)');
  });

  it('renders no band and no tooltip when bounds are null (rows without history unchanged)', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'plain', elapsedSeconds: 240, expectedSeconds: 300,
        expectedLowSeconds: null, expectedHighSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    expect(container.querySelector('.band')).toBeNull();
    const bar = container.querySelector('.g-bar') as HTMLElement;
    expect(bar.getAttribute('title')).toBeNull();
    // the p50 tick still renders as before
    expect(container.querySelector('.exp')).not.toBeNull();
  });
});

describe('CheckGantt — bar fill uses GPU-composited transform (perf+a11y #176)', () => {
  it('fill element uses transform: scaleX(fraction) not width, with transform-origin left', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'long', elapsedSeconds: 600, expectedSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
      check({ name: 'short', elapsedSeconds: 300, expectedSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    const fills = container.querySelectorAll('.g-bar i') as NodeListOf<HTMLElement>;
    // scaleX(1) for 100%, scaleX(0.5) for 50%
    expect(fills[0]!.style.transform).toBe('scaleX(1)');
    expect(fills[1]!.style.transform).toBe('scaleX(0.5)');
    expect(fills[0]!.style.transformOrigin).toBe('left');
    expect(fills[1]!.style.transformOrigin).toBe('left');
    // width must NOT be set as a percentage (fill amount driven by transform now)
    expect(fills[0]!.style.width).toBe('');
    expect(fills[1]!.style.width).toBe('');
  });

  it('queued faint fill uses scaleX(0.15)', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'wait', status: 'QUEUED', conclusion: null, elapsedSeconds: null, expectedSeconds: null }),
    ]} />);
    const fill = container.querySelector('.g-bar i') as HTMLElement;
    expect(fill.style.transform).toBe('scaleX(0.15)');
    expect(fill.style.transformOrigin).toBe('left');
  });
});

describe('CheckGantt', () => {
  it('the longest check defines 100%; others fill proportionally', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'long', elapsedSeconds: 600, expectedSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
      check({ name: 'short', elapsedSeconds: 300, expectedSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    const fills = container.querySelectorAll('.g-bar i') as NodeListOf<HTMLElement>;
    expect(fills[0]!.style.transform).toBe('scaleX(1)');
    expect(fills[1]!.style.transform).toBe('scaleX(0.5)');
  });

  it('renders the expected tick only when expectedSeconds is present, at expected/scale', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'with-exp', elapsedSeconds: 240, expectedSeconds: 540, status: 'IN_PROGRESS', conclusion: null }),
      check({ name: 'no-exp', elapsedSeconds: 540, expectedSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    const rows = container.querySelectorAll('.g-row');
    const tick = rows[0]!.querySelector('.exp') as HTMLElement;
    expect(tick).not.toBeNull();
    expect(tick.style.left).toBe('calc(100% - 2px)'); // scale = 540 → expected 540 at 100%, clamped to avoid clip
    expect(rows[1]!.querySelector('.exp')).toBeNull();
  });

  it('applies a color class per status', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'ok', status: 'COMPLETED', conclusion: 'SUCCESS' }),
      check({ name: 'run', status: 'IN_PROGRESS', conclusion: null, elapsedSeconds: 100, expectedSeconds: 300 }),
      check({ name: 'late', status: 'IN_PROGRESS', conclusion: null, elapsedSeconds: 600, expectedSeconds: 300 }),
      check({ name: 'bad', status: 'COMPLETED', conclusion: 'FAILURE' }),
      check({ name: 'wait', status: 'QUEUED', conclusion: null, elapsedSeconds: null, expectedSeconds: null }),
      check({ name: 'skip', status: 'COMPLETED', conclusion: 'SKIPPED', elapsedSeconds: null }),
    ]} />);
    const rows = Array.from(container.querySelectorAll('.g-row'));
    const kinds = rows.map((r) => r.className);
    expect(kinds[0]).toContain('g-done');
    expect(kinds[1]).toContain('g-running');
    expect(kinds[2]).toContain('g-overdue');
    expect(kinds[3]).toContain('g-failed');
    expect(kinds[4]).toContain('g-queued');
    expect(kinds[5]).toContain('g-skipped');
  });

  it('renders time text per status: done ✓, running elapsed/~expected, overdue ⚠, queued —', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'ok', status: 'COMPLETED', conclusion: 'SUCCESS', elapsedSeconds: 180 }),
      check({ name: 'run', status: 'IN_PROGRESS', conclusion: null, elapsedSeconds: 240, expectedSeconds: 540 }),
      check({ name: 'late', status: 'IN_PROGRESS', conclusion: null, elapsedSeconds: 3900, expectedSeconds: 600 }),
      check({ name: 'wait', status: 'QUEUED', conclusion: null, elapsedSeconds: null, expectedSeconds: null }),
      check({ name: 'bad', status: 'COMPLETED', conclusion: 'FAILURE', elapsedSeconds: 300 }),
    ]} />);
    expect(screen.getByText('3m ✓')).toBeInTheDocument();
    expect(screen.getByText('4m / ~9m')).toBeInTheDocument();
    expect(screen.getByText('1h 5m ⚠ overdue')).toBeInTheDocument();
    expect(screen.getByText('—')).toBeInTheDocument();
    expect(screen.getByText('5m ✗')).toBeInTheDocument();
  });

  it('gives queued checks a faint fixed fill instead of a zero-width bar', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'wait', status: 'QUEUED', conclusion: null, elapsedSeconds: null, expectedSeconds: null }),
    ]} />);
    const fill = container.querySelector('.g-bar i') as HTMLElement;
    expect(fill.style.transform).toBe('scaleX(0.15)');
  });

  it('links the check name to its run when url is present', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'linked', url: 'https://x/run9' }),
      check({ name: 'plain', url: null }),
    ]} />);
    expect(screen.getByRole('link', { name: 'linked' })).toHaveAttribute('href', 'https://x/run9');
    expect(screen.queryByRole('link', { name: 'plain' })).not.toBeInTheDocument();
  });

  it('required check renders before advisory check and no "advisory" divider is present', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'req-check', isRequired: true }),
      check({ name: 'lighthouse', isRequired: false }),
    ]} />);
    expect(screen.queryByText('advisory')).not.toBeInTheDocument();
    // required row still precedes advisory row in DOM order
    const items = Array.from(container.querySelectorAll('li'));
    const names = items.map((li) => li.textContent);
    expect(names.findIndex((t) => t?.includes('req-check')))
      .toBeLessThan(names.findIndex((t) => t?.includes('lighthouse')));
  });

  it('advisory row gets class g-advisory and required row does not', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'req-check', isRequired: true }),
      check({ name: 'lighthouse', isRequired: false }),
    ]} />);
    const rows = Array.from(container.querySelectorAll('.g-row'));
    const reqRow = rows.find((r) => r.textContent?.includes('req-check'))!;
    const advRow = rows.find((r) => r.textContent?.includes('lighthouse'))!;
    expect(advRow.classList.contains('g-advisory')).toBe(true);
    expect(reqRow.classList.contains('g-advisory')).toBe(false);
  });

  it('name tooltips: full name on every row, advisory annotated', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'req-check', isRequired: true }),
      check({ name: 'lighthouse', isRequired: false }),
    ]} />);
    const rows = Array.from(container.querySelectorAll('.g-row'));
    const advRow = rows.find((r) => r.textContent?.includes('lighthouse'))!;
    const reqRow = rows.find((r) => r.textContent?.includes('req-check'))!;
    const advName = advRow.querySelector('.g-name') as HTMLElement;
    const reqName = reqRow.querySelector('.g-name') as HTMLElement;
    expect(advName.title).toContain('advisory, does not gate merging');
    expect(advName.title).toContain(advName.textContent ?? '');
    // required rows tooltip the full (possibly truncated) name
    expect(reqName.title).toBe(reqName.textContent);
  });

});


describe('CheckGantt — workflow grouping (Y2)', () => {
  const rollup = (over: Partial<CheckView>): CheckView =>
    check({ workflowName: 'CI', ...over });

  it('renders no workflow headers when every check shares one workflow identity', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'a', workflowName: null }),
      check({ name: 'b', workflowName: null, isRequired: false }),
    ]} />);
    expect(container.querySelector('.g-workflow')).toBeNull();
    // and the same for a single named workflow
    const { container: c2 } = render(<CheckGantt stage="ci" checks={[
      rollup({ name: 'a' }), rollup({ name: 'b' }),
    ]} />);
    expect(c2.querySelector('.g-workflow')).toBeNull();
  });

  it('renders a muted header row per workflow when workflows mix', () => {
    render(<CheckGantt stage="ci" checks={[
      rollup({ name: 'ci' }),
      check({ name: 'ci-gate', workflowName: 'Auto-merge PRs', isRequired: false }),
    ]} />);
    expect(screen.getByText('CI')).toBeInTheDocument();
    expect(screen.getByText('Auto-merge PRs')).toBeInTheDocument();
  });

  it('ci-gate renders under the Auto-merge PRs header, after the rollup workflow rows', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'ci-gate', workflowName: 'Auto-merge PRs', isRequired: false }),
      rollup({ name: 'ci', isRequired: true }),
      rollup({ name: 'lighthouse', isRequired: false }),
    ]} />);
    const texts = Array.from(container.querySelectorAll('li')).map((li) => li.textContent ?? '');
    const idx = (m: (t: string) => boolean) => texts.findIndex(m);
    const ciHeader = idx((t) => t === 'CI');
    const ciRow = idx((t) => t.includes('ci') && !t.includes('ci-gate') && t !== 'CI');
    const lighthouseRow = idx((t) => t.includes('lighthouse'));
    const amHeader = idx((t) => t === 'Auto-merge PRs');
    const ciGateRow = idx((t) => t.includes('ci-gate'));
    // no "advisory" section divider
    expect(texts.includes('advisory')).toBe(false);
    // rollup workflow first: header, required row, then its advisory rows (no divider)
    expect(ciHeader).toBeLessThan(ciRow);
    expect(ciRow).toBeLessThan(lighthouseRow);
    // foreign workflow after rollup workflow rows, its checks under its own header
    expect(lighthouseRow).toBeLessThan(amHeader);
    expect(amHeader).toBeLessThan(ciGateRow);
  });

  it('null-workflow checks group last under an "other checks" header when mixed', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'legacy-check', workflowName: null, isRequired: false }),
      rollup({ name: 'ci', isRequired: true }),
    ]} />);
    const texts = Array.from(container.querySelectorAll('li')).map((li) => li.textContent ?? '');
    const otherIdx = texts.findIndex((t) => t === 'other checks');
    expect(otherIdx).toBeGreaterThan(texts.findIndex((t) => t === 'CI'));
    expect(otherIdx).toBeLessThan(texts.findIndex((t) => t.includes('legacy-check')));
  });

  it('keeps one shared time scale across workflow groups', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      rollup({ name: 'long', elapsedSeconds: 600, expectedSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
      check({ name: 'short', workflowName: 'Auto-merge PRs', isRequired: false,
        elapsedSeconds: 300, expectedSeconds: null, status: 'IN_PROGRESS', conclusion: null }),
    ]} />);
    const fills = container.querySelectorAll('.g-bar i') as NodeListOf<HTMLElement>;
    expect(fills[0]!.style.transform).toBe('scaleX(1)');
    expect(fills[1]!.style.transform).toBe('scaleX(0.5)');
  });
});

describe('CheckGantt — waitKind rendering', () => {
  it('blocked: shows ⊘ blocked on {blockedOn} and keeps faint gray bar', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'unit-tests', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, expectedSeconds: null,
        waitKind: 'blocked', blockedOn: 'static-checks', waitingSeconds: null, expectedRunnerWaitSeconds: null, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    expect(screen.getByText('⊘ blocked on static-checks')).toBeInTheDocument();
    // row keeps the g-queued class (faint gray bar)
    expect(container.querySelector('.g-queued')).not.toBeNull();
  });

  it('blocked: trims the reusable-workflow " /" suffix from the blockedOn display text', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'unit-tests', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, expectedSeconds: null,
        waitKind: 'blocked', blockedOn: 'static-checks /', waitingSeconds: null, expectedRunnerWaitSeconds: null, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    expect(screen.getByText('⊘ blocked on static-checks')).toBeInTheDocument();
  });

  it('runner with waitingSeconds: shows ⧗ waiting for runner · {dur}', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'big-tests', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, expectedSeconds: null,
        waitKind: 'runner', blockedOn: null, waitingSeconds: 90, expectedRunnerWaitSeconds: null, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    expect(screen.getByText('⧗ waiting for runner · 2m')).toBeInTheDocument();
  });

  it('runner with waitingSeconds and expectedRunnerWaitSeconds: appends (typical ~{dur})', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'big-tests', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, expectedSeconds: null,
        waitKind: 'runner', blockedOn: null, waitingSeconds: 90, expectedRunnerWaitSeconds: 120, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    expect(screen.getByText('⧗ waiting for runner · 2m (typical ~2m)')).toBeInTheDocument();
  });

  it('runner with null waitingSeconds: shows just ⧗ waiting for runner', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'big-tests', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, expectedSeconds: null,
        waitKind: 'runner', blockedOn: null, waitingSeconds: null, expectedRunnerWaitSeconds: null, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    expect(screen.getByText('⧗ waiting for runner')).toBeInTheDocument();
  });

  it('runner row gets striped bar fill (g-runner-wait class)', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'big-tests', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, expectedSeconds: null,
        waitKind: 'runner', blockedOn: null, waitingSeconds: 90, expectedRunnerWaitSeconds: null, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    expect(container.querySelector('.g-runner-wait')).not.toBeNull();
  });

  it('runner amber threshold: turns amber when waitingSeconds > 2× expected', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'big-tests', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, expectedSeconds: null,
        waitKind: 'runner', blockedOn: null, waitingSeconds: 250, expectedRunnerWaitSeconds: 120, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    // 250 > 2×120=240 → amber
    expect(container.querySelector('.g-runner-wait-amber')).not.toBeNull();
  });

  it('runner not-amber when waitingSeconds ≤ 2× expected', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'big-tests', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, expectedSeconds: null,
        waitKind: 'runner', blockedOn: null, waitingSeconds: 240, expectedRunnerWaitSeconds: 120, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    // 240 = 2×120 → not over threshold (must be strictly greater)
    expect(container.querySelector('.g-runner-wait-amber')).toBeNull();
  });

  it('unknown and null waitKind: keeps the plain — dash (unchanged)', () => {
    const { getAllByText } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'u', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, waitKind: 'unknown',
        blockedOn: null, waitingSeconds: null, expectedRunnerWaitSeconds: null, flakeRatePct: null, likelyFlake: false }),
      check({ name: 'n', status: 'QUEUED', conclusion: null,
        elapsedSeconds: null, waitKind: null,
        blockedOn: null, waitingSeconds: null, expectedRunnerWaitSeconds: null, flakeRatePct: null, likelyFlake: false }),
    ]} />);
    expect(getAllByText('—')).toHaveLength(2);
  });
});

describe('CheckGantt — flake radar annotation (issue #37)', () => {
  const failed = (over: Partial<CheckView>) => check({
    name: 'flaky-e2e', status: 'COMPLETED', conclusion: 'FAILURE', ...over });

  it('a likelyFlake failed row appends the ⚐ annotation with its rate and re-run advice', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      failed({ elapsedSeconds: 120, likelyFlake: true, flakeRatePct: 23.4 }),
    ]} />);
    expect(container.querySelector('.g-t')!.textContent)
      .toBe('2m ✗ · ⚐ flakes 23% — likely flake, consider re-run');
  });

  it('the row stays red (g-failed) — the annotation never recolors it', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      failed({ elapsedSeconds: 120, likelyFlake: true, flakeRatePct: 40 }),
    ]} />);
    const row = container.querySelector('.g-row')!;
    expect(row.classList.contains('g-failed')).toBe(true);
  });

  it('a failed row that is not likelyFlake renders the plain ✗ text', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      failed({ elapsedSeconds: 120, likelyFlake: false, flakeRatePct: 10 }),
    ]} />);
    expect(container.querySelector('.g-t')!.textContent).toBe('2m ✗');
  });

  it('likelyFlake never annotates non-failed rows (e.g. a green check)', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ conclusion: 'SUCCESS', elapsedSeconds: 120,
        likelyFlake: false, flakeRatePct: 50 }),
    ]} />);
    expect(container.querySelector('.g-t')!.textContent).toBe('2m ✓');
  });
});

describe('CheckGantt — duration-regression badge (issue #41)', () => {
  const REG = { priorP50Secs: 240, recentP50Secs: 600, ratio: 2.5,
    sinceApprox: '2026-06-10T14:00:00Z' };

  it('renders the ↑ marker with the p50 step + onset in the title', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'build-test', regressed: true, regression: REG }),
    ]} />);
    const badge = container.querySelector('.g-regress') as HTMLElement;
    expect(badge).not.toBeNull();
    expect(badge.textContent).toBe('↑');
    expect(badge.title).toContain('duration regression: p50 4m → 10m');
    expect(badge.title).toContain('since ');
  });

  it('no marker on non-regressed checks (and on pre-upgrade payloads without the field)', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'plain', regressed: false, regression: null }),
      check({ name: 'pre-upgrade' }), // fields absent entirely
    ]} />);
    expect(container.querySelector('.g-regress')).toBeNull();
  });

  it('falls back to a generic title when the detail object is missing', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'build-test', regressed: true }),
    ]} />);
    const badge = container.querySelector('.g-regress') as HTMLElement;
    expect(badge.title).toBe('duration regression');
  });
});

describe('CheckGantt — spot-reclaim re-run marker (issue #46)', () => {
  const cancelled = (over: Partial<CheckView> = {}) =>
    check({ name: 'spot-killed', conclusion: 'CANCELLED', elapsedSeconds: 120, ...over });

  it('a CANCELLED row with rerunInProgress shows the ↻ do-nothing advice', () => {
    render(<CheckGantt stage="ci" checks={[cancelled({ rerunInProgress: true })]} />);
    expect(screen.getByText(/↻ re-run in progress — likely spot reclaim, do nothing/))
      .toBeInTheDocument();
  });

  it('the row stays in the failed style (g-failed) — the marker never recolors it', () => {
    const { container } = render(
      <CheckGantt stage="ci" checks={[cancelled({ rerunInProgress: true })]} />);
    expect(container.querySelector('.g-row')!.className).toContain('g-failed');
  });

  it('a CANCELLED row without the flag (or on a pre-upgrade payload) renders the plain ✗', () => {
    render(<CheckGantt stage="ci" checks={[cancelled()]} />);
    expect(screen.getByText('2m ✗')).toBeInTheDocument();
    expect(screen.queryByText(/re-run in progress/)).toBeNull();
  });

  it('a FAILURE row never gets the spot-reclaim advice (CANCELLED-only)', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'real-fail', conclusion: 'FAILURE', elapsedSeconds: 120, rerunInProgress: true }),
    ]} />);
    expect(screen.queryByText(/likely spot reclaim/)).toBeNull();
  });

  // KinDash#22707: a FAILURE its own workflow run is re-running is not terminal.
  it('a superseded FAILURE (flag set) reads "superseded — re-run in progress"', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'ci', conclusion: 'FAILURE', elapsedSeconds: 8, rerunInProgress: true }),
    ]} />);
    expect(screen.getByText(/↻ superseded — re-run in progress/)).toBeInTheDocument();
  });

  it('a FAILURE without the flag stays a plain ✗', () => {
    render(<CheckGantt stage="ci" checks={[
      check({ name: 'real-fail', conclusion: 'FAILURE', elapsedSeconds: 120 }),
    ]} />);
    expect(screen.queryByText(/superseded/)).toBeNull();
  });

  it('the marker takes precedence over the flake annotation on a cancelled flaky row', () => {
    render(<CheckGantt stage="ci" checks={[
      cancelled({ rerunInProgress: true, likelyFlake: true, flakeRatePct: 40 }),
    ]} />);
    expect(screen.getByText(/re-run in progress/)).toBeInTheDocument();
    expect(screen.queryByText(/likely flake, consider re-run/)).toBeNull();
  });
});

describe('CheckGantt — a11y: accessible list label + progressbar bars (#173)', () => {
  it('the <ul> has an aria-label derived from the stage context', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'ESLint', status: 'IN_PROGRESS', conclusion: null, elapsedSeconds: 60, expectedSeconds: 120 }),
    ]} />);
    const ul = container.querySelector('ul.checks.gantt')!;
    expect(ul.getAttribute('aria-label')).toBeTruthy();
    expect(ul.getAttribute('aria-label')).toContain('ci');
  });

  it('each bar has role="progressbar" with aria-valuenow/min/max and aria-label', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'ESLint', status: 'IN_PROGRESS', conclusion: null, elapsedSeconds: 300, expectedSeconds: 600 }),
    ]} />);
    // scale = 600; elapsed 300 → fill 0.5 → 50%
    const bar = container.querySelector('.g-bar')!;
    expect(bar.getAttribute('role')).toBe('progressbar');
    expect(bar.getAttribute('aria-valuemin')).toBe('0');
    expect(bar.getAttribute('aria-valuemax')).toBe('100');
    expect(Number(bar.getAttribute('aria-valuenow'))).toBeCloseTo(50, 0);
    const label = bar.getAttribute('aria-label')!;
    expect(label).toContain('ESLint');
  });

  it('queued bar has aria-valuenow=15 (faint fill fraction × 100)', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'big-tests', status: 'QUEUED', conclusion: null, elapsedSeconds: null, expectedSeconds: null }),
    ]} />);
    const bar = container.querySelector('.g-bar')!;
    expect(bar.getAttribute('role')).toBe('progressbar');
    expect(Number(bar.getAttribute('aria-valuenow'))).toBeCloseTo(15, 0);
  });

  it('bar aria-label includes the check state', () => {
    const { container } = render(<CheckGantt stage="ci" checks={[
      check({ name: 'Build', status: 'COMPLETED', conclusion: 'SUCCESS', elapsedSeconds: 120 }),
    ]} />);
    const bar = container.querySelector('.g-bar')!;
    const label = bar.getAttribute('aria-label')!;
    expect(label).toContain('Build');
    expect(label.toLowerCase()).toMatch(/done|success|complete/);
  });
});

describe('CheckGantt — persistent inline legend (#185)', () => {
  it('renders the bar-vocabulary key only when showLegend is set', () => {
    const checks = [check({})];
    const { container, rerender } = render(<CheckGantt stage="ci" checks={checks} />);
    expect(container.querySelector('.gantt-inline-legend')).toBeNull(); // default off (PrRow per-stage)
    rerender(<CheckGantt stage="ci" checks={checks} showLegend />);
    const legend = container.querySelector('.gantt-inline-legend')!;
    expect(legend).not.toBeNull();
    expect(legend.textContent).toContain('done');
    expect(legend.textContent).toContain('failed');
    // swatches reuse the .g-bar structure → the #172 failed/overdue textures apply
    expect(legend.querySelectorAll('.gil-bar.g-bar').length).toBe(4);
  });
});
