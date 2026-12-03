import { describe, expect, it, vi } from 'vitest'
import { SHARE_LIMITS } from './bridge'
import { ALLOWED } from '@/features/sessions/composer/useImageAttachments'
import { isHeic } from '@/features/sessions/composer/heicConvert'
import { SHARE_IMAGE_TYPES, readSharedFile, sharedFileName } from './shareTransfer'

const b64 = (bytes: number[]) => btoa(String.fromCharCode(...bytes))

/** A `readShareChunk` that serves `chunks` in order, then `""`. */
function serving(chunks: string[]) {
  return vi.fn(async (_id: string, _index: string, offset: string) => {
    let at = 0
    for (const c of chunks) {
      if (String(at) === offset) return c
      at += atob(c).length
    }
    return ''
  })
}

describe('readSharedFile', () => {
  it('reassembles the chunks into a File, asking with decimal-string index and offsets', async () => {
    const readShareChunk = serving([b64([1, 2, 3]), b64([4, 5])])
    const file = await readSharedFile({ readShareChunk }, 's1', 2, { name: 'shot.png', mime: 'image/png', size: 5 })
    expect([...new Uint8Array(await file.arrayBuffer())]).toEqual([1, 2, 3, 4, 5])
    expect(file.type).toBe('image/png')
    expect(file.name).toBe('shot.png')
    expect(readShareChunk.mock.calls).toEqual([['s1', '2', '0'], ['s1', '2', '3'], ['s1', '2', '5']])
  })

  it('rejects when the total differs from the declared size', async () => {
    const readShareChunk = serving([b64([1, 2, 3])])
    await expect(readSharedFile({ readShareChunk }, 's1', 0, { name: 'a.png', mime: 'image/png', size: 4 }))
      .rejects.toThrow(/size/)
  })

  it('rejects an oversize total before asking for the next chunk', async () => {
    const readShareChunk = serving([b64([1, 2, 3]), b64([4, 5, 6]), b64([7])])
    await expect(readSharedFile({ readShareChunk }, 's1', 0, { name: 'a.png', mime: 'image/png', size: 4 }))
      .rejects.toThrow(/size/)
    expect(readShareChunk).toHaveBeenCalledTimes(2)
  })

  it('rejects a declared size over the limit without reading', async () => {
    const readShareChunk = serving([])
    const size = SHARE_LIMITS.shareMaxFileBytes + 1
    await expect(readSharedFile({ readShareChunk }, 's1', 0, { name: 'a.png', mime: 'image/png', size }))
      .rejects.toThrow(/size/)
    expect(readShareChunk).not.toHaveBeenCalled()
  })

  it('rejects a chunk larger than the chunk limit', async () => {
    const big = btoa('x'.repeat(SHARE_LIMITS.shareChunkBytes + 1))
    const readShareChunk = vi.fn(async () => big)
    await expect(readSharedFile({ readShareChunk }, 's1', 0,
      { name: 'a.png', mime: 'image/png', size: SHARE_LIMITS.shareMaxFileBytes })).rejects.toThrow(/chunk/)
  })

  it('rejects a non-image type without reading', async () => {
    const readShareChunk = serving([b64([1])])
    await expect(readSharedFile({ readShareChunk }, 's1', 0, { name: 'a.apk', mime: 'application/vnd.android.package-archive', size: 1 }))
      .rejects.toThrow(/type/)
    expect(readShareChunk).not.toHaveBeenCalled()
  })

  it('rejects an over-long base64 chunk before decoding it', async () => {
    const decode = vi.spyOn(globalThis, 'atob')
    const longest = 4 * Math.ceil(SHARE_LIMITS.shareChunkBytes / 3)
    const readShareChunk = vi.fn(async () => 'A'.repeat(longest + 4))
    await expect(readSharedFile({ readShareChunk }, 's1', 0,
      { name: 'a.png', mime: 'image/png', size: SHARE_LIMITS.shareMaxFileBytes })).rejects.toThrow(/chunk/)
    expect(decode).not.toHaveBeenCalled()
    decode.mockRestore()
  })

  it('rejects a chunk that is not base64', async () => {
    const readShareChunk = vi.fn(async () => '<not base64>')
    await expect(readSharedFile({ readShareChunk }, 's1', 0, { name: 'a.png', mime: 'image/png', size: 3 }))
      .rejects.toThrow()
  })
})

describe('sharedFileName', () => {
  it('keeps a plain name with the right extension', () => {
    expect(sharedFileName('Screenshot 1.png', 'image/png', 0)).toBe('Screenshot 1.png')
  })

  it('drops any path and control characters', () => {
    expect(sharedFileName('../../etc/pa\u0000ss<wd>.jpg', 'image/jpeg', 0)).toBe('pass_wd_.jpg')
    expect(sharedFileName('C:\\x\\y.gif', 'image/gif', 0)).toBe('y.gif')
  })

  it('forces the extension to match the type', () => {
    expect(sharedFileName('evil.html', 'image/png', 0)).toBe('evil.html.png')
  })

  it('falls back to a numbered name and caps the length', () => {
    expect(sharedFileName('', 'image/webp', 1)).toBe('shared-2.webp')
    expect(sharedFileName(42 as unknown as string, 'image/png', 0)).toBe('shared-1.png')
    expect(sharedFileName(`${'a'.repeat(500)}.png`, 'image/png', 0).length).toBeLessThanOrEqual(100)
  })
})

describe('SHARE_IMAGE_TYPES', () => {
  it('is the contract list', () => {
    expect(Object.keys(SHARE_IMAGE_TYPES).sort()).toEqual([...SHARE_LIMITS.shareImageTypes].sort())
  })

  it('is taken by the composer upload: each type is ALLOWED, or HEIC that it converts first', () => {
    for (const mime of Object.keys(SHARE_IMAGE_TYPES)) {
      expect(ALLOWED.includes(mime) || isHeic(new File([], 'x', { type: mime })), mime).toBe(true)
    }
  })
})
