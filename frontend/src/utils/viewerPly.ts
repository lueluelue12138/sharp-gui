import { PackedSplats, SplatFileType } from '@sparkjsdev/spark';

const PREFIX_BYTES = 8192;
const BATCH_SIZE = 131072;
// Spark 2 shares four decode workers across loads. Keep input bounded to
// four batches (~118 MiB), even if the next scene is on a fast local disk.
const MAX_JOBS = 4;
type Progress = (event: Pick<ProgressEvent, 'loaded' | 'total'>) => void;

// Only a single fixed-width vertex element can be sliced without changing
// the meaning of the file. Leave compressed, indexed and metadata PLYs to Spark.
export function parsePreviewPly(prefix: Uint8Array, size: number) {
  const text = new TextDecoder('latin1').decode(prefix);
  const end = /^end_header\r?\n/m.exec(text);
  if (!end) return null;
  const length = end.index + end[0].length;
  const header = text.slice(0, length);
  if (/[^\t\n\r -~]/.test(header)) return null;
  const lines = header.trim().split(/\r?\n/).filter(line => !line.startsWith('comment '));
  if (lines.shift() !== 'ply' || lines.shift() !== 'format binary_little_endian 1.0') return null;
  const vertices = /^element vertex (\d+)$/.exec(lines.shift() ?? '');
  if (!vertices || lines.pop() !== 'end_header') return null;
  const count = Number(vertices[1]);
  const stride = lines.length * 4;
  if (count < 1 || !Number.isSafeInteger(count) || length + stride * count !== size) return null;
  const names = new Set(lines);
  const fields = ['x', 'y', 'z', 'scale_0', 'scale_1', 'scale_2', 'opacity',
    'rot_0', 'rot_1', 'rot_2', 'rot_3', 'f_dc_0', 'f_dc_1', 'f_dc_2'];
  for (let i = 0; i < 45; i++) fields.push(`f_rest_${i}`);
  if (fields.length !== lines.length || !fields.every(key => names.has(`property float ${key}`))) return null;
  return { count, stride, length, header };
}

async function decodeBatch(bytes: Uint8Array) {
  // Use Spark's existing worker pool and encoder. The stream transfers
  // ownership of the batch instead of copying it on the UI thread.
  const stream = new ReadableStream<Uint8Array>({
    start(controller) { controller.enqueue(bytes); controller.close(); },
  });
  return new PackedSplats({ stream, streamLength: bytes.length, fileType: SplatFileType.PLY }).initialized;
}

export async function loadPreviewPly(
  url: string, size: number, signal: AbortSignal, progress: Progress,
) {
  if (size < 128 * 1024 * 1024 || size > 1024 * 1024 * 1024 || !(navigator.hardwareConcurrency >= 6)) return null;
  const response = await fetch(url, { signal, redirect: 'error' });
  if (!response.ok || !response.body || Number(response.headers.get('Content-Length')) !== size) {
    await response.body?.cancel();
    return null;
  }
  return decodePreviewPly(response.body, size, signal, progress);
}

// Batches may finish out of order. Preserve the original vertex index
// for every attribute so picking, editing and the decoded cache agree.
export async function decodePreviewPly(
  stream: ReadableStream<Uint8Array>, size: number, signal: AbortSignal, progress: Progress,
  decode = decodeBatch,
) {
  const reader = stream.getReader();
  const output = new PackedSplats();
  let remaining: Uint8Array = new Uint8Array(0);
  async function fill(buffer: Uint8Array) {
    let offset = 0;
    while (offset < buffer.length) {
      if (!remaining.length) {
        const next = await reader.read();
        if (next.done) throw new Error('Incomplete PLY');
        remaining = next.value;
      }
      const take = Math.min(remaining.length, buffer.length - offset);
      buffer.set(remaining.subarray(0, take), offset);
      remaining = remaining.subarray(take);
      offset += take;
    }
  }

  const pending = new Set<Promise<void>>();
  let completed = 0;
  let failed = false;
  try {
    const prefix = new Uint8Array(PREFIX_BYTES);
    await fill(prefix);
    const layout = parsePreviewPly(prefix, size);
    if (!layout) return null;
    const { count, stride, length, header } = layout;
    const encoder = new TextEncoder();
    const buffers = [0, 1, 2, 3].map(level => output.ensureSplatsSh(level, count));
    for (let start = 0; start < count; start += BATCH_SIZE) {
      if (pending.size >= MAX_JOBS) await Promise.race(pending);
      if (failed || signal.aborted) return null;
      const rows = Math.min(BATCH_SIZE, count - start);
      const head = encoder.encode(header.replace(/^element vertex \d+/m, `element vertex ${rows}`));
      const bytes = new Uint8Array(head.length + rows * stride);
      bytes.set(head);
      if (!start) bytes.set(prefix.subarray(length), head.length);
      await fill(bytes.subarray(head.length + (start ? 0 : prefix.length - length)));
      if (signal.aborted || failed) return null;
      const job = decode(bytes).then(part => {
        if (signal.aborted || failed) return;
        if (part.numSplats !== rows || (completed && JSON.stringify(part.splatEncoding) !== JSON.stringify(output.splatEncoding))) {
          throw new Error('Inconsistent PLY encoding');
        }
        output.splatEncoding = part.splatEncoding;
        const source = [part.packedArray, part.extra.sh1, part.extra.sh2, part.extra.sh3];
        for (let level = 0; level < buffers.length; level++) {
          const words = level === 1 ? 2 : 4;
          const input = source[level];
          if (!(input instanceof Uint32Array) || input.length < rows * words) throw new Error('Incomplete PLY batch');
          buffers[level].set(input.subarray(0, rows * words), start * words);
        }
        completed += rows;
        progress({ loaded: length + completed * stride, total: size });
      }).catch(() => { failed = true; }).finally(() => pending.delete(job));
      pending.add(job);
    }
    await Promise.all(pending);
    if (failed || signal.aborted || completed !== count || remaining.length || !(await reader.read()).done) return null;
    output.numSplats = count;
    return output;
  } finally {
    // Jobs already running in Spark cannot be aborted. Ignore late replies.
    failed = true;
    await reader.cancel().catch(() => undefined);
  }
}
