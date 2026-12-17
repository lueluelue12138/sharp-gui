import type { PackedSplats, SplatMesh } from '@sparkjsdev/spark';

// Retain at most one previous model's CPU buffers, never a WebGL texture,
// editor state, stream or worker. No extra copy of the original PLY.
const MAX_BYTES = 128 * 1024 * 1024;

export async function modelValidator(url: string, size: number | null) {
  if (!url.startsWith('/files/') || !size) return null;
  try {
    const response = await fetch(url, {
      method: 'HEAD', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(2500),
    });
    const tag = response.headers.get('etag');
    return response.ok && tag && !tag.startsWith('W/') && Number(response.headers.get('content-length')) === size
      ? tag : null;
  } catch {
    return null;
  }
}

export function decodedBuffers(packed: PackedSplats | undefined) {
  if (!packed?.packedArray || packed.lodSplats || !packed.numSplats) return null;
  const extra: Record<string, Uint32Array> = {};
  let bytes = packed.packedArray.buffer.byteLength;
  for (const key of ['sh1', 'sh2', 'sh3']) {
    const array = packed.extra[key];
    if (array == null) continue;
    if (!(array instanceof Uint32Array)) return null;
    bytes += array.buffer.byteLength;
    extra[key] = array;
  }
  if (bytes > MAX_BYTES) return null;
  return { packedArray: packed.packedArray, numSplats: packed.numSplats, extra, splatEncoding: packed.splatEncoding };
}

export function createViewerCache() {
  const validators = new WeakMap<SplatMesh, { key: string; tag: Promise<string | null> }>();
  let previous: { key: string; tag: Promise<string | null>; data: NonNullable<ReturnType<typeof decodedBuffers>> } | null = null;

  return {
    track(mesh: SplatMesh, key: string, tag: Promise<string | null>) {
      validators.set(mesh, { key, tag });
    },
    release(mesh: SplatMesh) {
      const identity = validators.get(mesh);
      const data = identity && decodedBuffers(mesh.packedSplats);
      if (identity && data) previous = { ...identity, data };
      mesh.dispose();
    },
    take(key: string) {
      const entry = previous;
      previous = null;
      return entry?.key === key ? entry : null;
    },
  };
}
