import { vi } from 'vitest'

/** Factory for `vi.mock('@/shell/notify', ...)`: `notify` is callable and carries spy kinds.
 *  Usage: `vi.mock('@/shell/notify', async () => (await import('@/test/mockNotify')).notifyModuleMock())`. */
export function notifyModuleMock() {
  const notify = Object.assign(vi.fn(), {
    success: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
    error: vi.fn(),
    dismiss: vi.fn(),
  })
  return { notify }
}
