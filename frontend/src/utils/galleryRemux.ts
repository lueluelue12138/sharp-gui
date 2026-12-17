import { openGalleryVideoStream } from '@/api/photoGallery';

// MP4 fragments carry the original AVC packets, plus AAC from the same source clock.
const MIME = 'video/mp4; codecs="avc1.640028, mp4a.40.2"';
const KEEP_BEHIND = 12;
const MAX_AHEAD_SECONDS = 24;
const MAX_AHEAD_BYTES = 48 * 1024 * 1024;

function idle(buffer: SourceBuffer) {
  if (!buffer.updating) return;
  return new Promise<void>((resolve) => {
    buffer.addEventListener('updateend', () => resolve(), { once: true });
  });
}

export function attachGalleryRemux(
  video: HTMLVideoElement,
  url: string,
  duration: number,
  bitrate: number,
  initialTime: number,
  onFailure: () => void,
) {
  const managed = (window as Window & { ManagedMediaSource?: typeof MediaSource }).ManagedMediaSource;
  const Source = window.MediaSource ?? managed;
  if (!Source?.isTypeSupported(MIME)) return;

  const media = new Source();
  const objectUrl = URL.createObjectURL(media);
  const remotePlayback = video.disableRemotePlayback;
  const ahead = bitrate > 0 ? Math.min(MAX_AHEAD_SECONDS, MAX_AHEAD_BYTES * 8 / bitrate) : MAX_AHEAD_SECONDS;
  let buffer: SourceBuffer | undefined;
  let active: AbortController | undefined;
  let requestedTime = -1;
  let disposed = false;

  const feed = async (sb: SourceBuffer, start: number, signal: AbortSignal) => {
    await idle(sb);
    if (signal.aborted) return;
    if (media.readyState === 'open') sb.abort(); // discard any partial box from the old request
    if (sb.buffered.length) {
      sb.remove(0, Infinity);
      await idle(sb);
      if (signal.aborted) return;
    }
    // Reverse the one-second timestamp offset in build_browser_remux_command.
    sb.timestampOffset = -1;
    const reader = await openGalleryVideoStream(url, start, signal);
    let lastTrim = start;
    while (!signal.aborted) {
      const ranges = sb.buffered;
      const time = video.currentTime;
      if (ranges.length && ranges.end(ranges.length - 1) >= requestedTime) requestedTime = -1;
      if (ranges.length && time - lastTrim > 6 && time > KEEP_BEHIND) {
        lastTrim = time;
        sb.remove(0, time - KEEP_BEHIND);
        await idle(sb);
        continue;
      }
      if (ranges.length && ranges.end(ranges.length - 1) - time > ahead) {
        // Backpressure also pauses FFmpeg when the viewer pauses the video.
        await new Promise((resolve) => window.setTimeout(resolve, 250));
        continue;
      }
      const { done, value } = await reader.read();
      if (signal.aborted) return;
      if (done) {
        if (!sb.buffered.length || sb.buffered.end(sb.buffered.length - 1) < duration - 1) {
          throw new Error('Incomplete video stream');
        }
        media.endOfStream();
        return;
      }
      sb.appendBuffer(value);
      await idle(sb);
    }
  };

  const startAt = (time: number) => {
    // Restoring currentTime on loadedmetadata can fire a seek for the very
    // position whose first fragment is still in flight.
    if (!buffer || disposed || Math.abs(requestedTime - time) < 0.001) return;
    requestedTime = time;
    active?.abort();
    const controller = new AbortController();
    active = controller;
    void feed(buffer, time, controller.signal).catch(() => {
      if (!controller.signal.aborted && !disposed) onFailure();
    });
  };
  const seek = () => {
    if (!buffer) return;
    const time = video.currentTime;
    const ranges = buffer.buffered;
    for (let i = 0; i < ranges.length; i++) {
      if (ranges.start(i) <= time && time <= ranges.end(i)) return;
    }
    startAt(Math.min(time, Math.max(0, duration - 0.1)));
  };
  const open = () => {
    try {
      media.duration = duration;
      buffer = media.addSourceBuffer(MIME);
      startAt(initialTime);
    } catch {
      onFailure();
    }
  };
  media.addEventListener('sourceopen', open, { once: true });
  video.addEventListener('seeking', seek);
  if (Source === managed) video.disableRemotePlayback = true;
  video.src = objectUrl;

  return () => {
    disposed = true;
    active?.abort();
    media.removeEventListener('sourceopen', open);
    video.removeEventListener('seeking', seek);
    video.disableRemotePlayback = remotePlayback;
    URL.revokeObjectURL(objectUrl);
  };
}
