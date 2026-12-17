import { useCallback, useEffect, useRef, useState } from 'react';

import { getGalleryVideoSources } from '@/api/photoGallery';
import { attachGalleryRemux } from '@/utils/galleryRemux';

import type { PhotoItem } from '@/types';

interface PlaybackControls {
  play: () => void;
  pause: () => void;
  seek: (time: number, immediate: boolean) => void;
}

const TAP_DELAY_MS = 150;
const REPEAT_TAP_DELAY_MS = 270;
const SEEK_RECOVERY_MS = 5000;

export const useGalleryPlayback = (photo: PhotoItem | null, modelVideo: string | null) => {
  const sources = getGalleryVideoSources(photo);
  const original = photo ? sources?.original : modelVideo;
  const remux = sources?.remux;
  const audioUrl = sources?.audio;
  const duration = photo?.duration ?? 0;
  const bitrate = photo?.bitrate ?? 0;
  const videoRef = useRef<HTMLVideoElement>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const pendingSeek = useRef<number | null>(null);
  const controls = useRef<PlaybackControls | null>(null);
  const [isVideoPlaying, setPlaying] = useState(false);
  const [isVideoWaiting, setWaiting] = useState(false);
  const [videoError, setError] = useState(false);
  const [videoVolume, setVideoVolume] = useState(1);
  const [videoMuted, setVideoMuted] = useState(false);

  useEffect(() => {
    const video = videoRef.current;
    if (!original || !video) return;

    let playing = false;
    let disposed = false;
    let generation = 0;
    let destroyStream: (() => void) | undefined;
    let resumeAt = 0;
    let audioStart = 0;
    let audioFailed = false;
    let buffering = true;
    let lastSeek = -Infinity;
    let seekTimer: number | undefined;
    let waitTimer: number | undefined;
    let playAttempt = 0;

    const showWaiting = (waiting: boolean) => {
      window.clearTimeout(waitTimer);
      if (waiting) waitTimer = window.setTimeout(() => setWaiting(true), 350);
      else setWaiting(false);
    };

    const clearSeek = () => {
      window.clearTimeout(seekTimer);
      pendingSeek.current = null;
    };

    const seek = (time: number, immediate: boolean) => {
      // Update the thumb on every tap, but only send the final destination to
      // the decoder. A drag already has an explicit end so it needs no delay.
      const repeating = pendingSeek.current !== null || video.seeking;
      window.clearTimeout(seekTimer);
      pendingSeek.current = time;
      const commit = () => {
        if (disposed || !video.readyState) return; // loadedmetadata will pick it up
        clearSeek();
        if (Math.abs(video.currentTime - time) < 0.001) return;
        lastSeek = performance.now();
        resumeAt = time;
        video.currentTime = time;
      };
      if (immediate) commit();
      else seekTimer = window.setTimeout(commit, repeating ? REPEAT_TAP_DELAY_MS : TAP_DELAY_MS);
    };

    const stopAudio = () => {
      const audio = audioRef.current;
      if (!audio) return;
      video.muted = audio.muted;
      audioRef.current = null;
      audio.pause();
      audio.removeAttribute('src');
      audio.load();
    };

    // Compatibility fallback for browsers without MediaSource or older servers.
    // Keep the video clock authoritative even while waiting for data.
    const syncAudio = () => {
      if (!audioUrl || destroyStream || audioFailed || !playing || buffering || video.paused || video.seeking) return;
      let audio = audioRef.current;
      const time = video.currentTime;
      if (audio && audio.readyState >= 2 && Math.abs(audioStart + audio.currentTime - time) > 0.5) {
        stopAudio();
        audio = null;
      }
      if (!audio) {
        audio = new Audio();
        audioStart = time;
        const url = new URL(audioUrl, location.href);
        url.searchParams.set('start', time.toFixed(3));
        audio.src = url.href;
        audioRef.current = audio;
        audio.volume = video.volume;
        audio.muted = video.muted;
        video.muted = true;
      }
      if (audio.paused) {
        void audio.play().catch((error: DOMException) => {
          if (audioRef.current !== audio || error.name === 'AbortError') return;
          audioFailed = true;
          stopAudio();
        });
      }
    };

    const pause = () => {
      playAttempt++;
      playing = false;
      buffering = true;
      showWaiting(false);
      setPlaying(false);
      video.pause();
      audioRef.current?.pause();
    };

    const play = () => {
      playing = true;
      setPlaying(true);
      if (!video.getAttribute('src')) return;
      const current = generation;
      const attempt = ++playAttempt;
      void video.play().catch((error: DOMException) => {
        if (current !== generation || attempt !== playAttempt || disposed || error.name === 'AbortError') return;
        if (error.name === 'NotAllowedError') pause();
        else failed();
      });
    };

    const failed = () => {
      if (disposed) return;
      if (pendingSeek.current !== null || performance.now() - lastSeek < SEEK_RECOVERY_MS) {
        // A cancelled range request can leave the browser's source unusable.
        // Retry the latest position once, ignoring stale errors from previous loads.
        load(Boolean(destroyStream));
      } else if (destroyStream) {
        load(false);
      } else {
        generation++;
        clearSeek();
        pause();
        stopAudio();
        setError(true);
      }
    };

    const load = (useRemux: boolean) => {
      const current = ++generation;
      resumeAt = pendingSeek.current ?? (video.readyState >= 1 ? video.currentTime : resumeAt);
      clearSeek();
      lastSeek = -Infinity;
      stopAudio();
      destroyStream?.();
      destroyStream = undefined;
      video.pause();
      video.removeAttribute('src');
      video.load();
      setError(false);
      buffering = true;
      showWaiting(playing);
      if (useRemux && remux && duration > 0) {
        destroyStream = attachGalleryRemux(video, remux, duration, bitrate, resumeAt, () => {
          if (!disposed && current === generation) failed();
        });
      }
      if (!destroyStream) video.src = original;
      if (playing) play();
    };

    const ready = () => {
      const target = pendingSeek.current ?? resumeAt;
      clearSeek();
      if (Math.abs(video.currentTime - target) > 0.05) video.currentTime = target;
      resumeAt = 0;
      if (playing && video.paused) play();
    };
    const waiting = (event: Event) => {
      buffering = true;
      showWaiting(playing);
      if (event.type === 'seeking') stopAudio();
      else audioRef.current?.pause();
    };
    const running = () => {
      if (video.paused) return;
      playing = true;
      setPlaying(true);
      buffering = false;
      showWaiting(false);
      syncAudio();
    };
    const seeked = () => {
      // A seek inside the buffer may complete without another 'playing' event.
      if (playing && !video.seeking && video.readyState >= 3) running();
    };
    const paused = () => {
      if (video.paused && video.readyState >= 1 && !video.error) pause();
    };
    const ended = () => {
      pause();
      stopAudio();
    };
    const onError = () => {
      if (video.error) failed();
    };
    controls.current = { play, pause, seek };
    video.addEventListener('loadedmetadata', ready);
    video.addEventListener('waiting', waiting);
    video.addEventListener('seeking', waiting);
    video.addEventListener('seeked', seeked);
    video.addEventListener('playing', running);
    video.addEventListener('pause', paused);
    video.addEventListener('timeupdate', syncAudio);
    video.addEventListener('ended', ended);
    video.addEventListener('error', onError);
    setPlaying(false);
    setVideoVolume(1);
    setVideoMuted(false);
    load(Boolean(remux));
    return () => {
      disposed = true;
      clearSeek();
      window.clearTimeout(waitTimer);
      generation++;
      controls.current = null;
      video.removeEventListener('loadedmetadata', ready);
      video.removeEventListener('waiting', waiting);
      video.removeEventListener('seeking', waiting);
      video.removeEventListener('seeked', seeked);
      video.removeEventListener('playing', running);
      video.removeEventListener('pause', paused);
      video.removeEventListener('timeupdate', syncAudio);
      video.removeEventListener('ended', ended);
      video.removeEventListener('error', onError);
      stopAudio();
      destroyStream?.();
      video.pause();
      video.removeAttribute('src');
      video.load();
    };
  }, [original, remux, audioUrl, duration, bitrate]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    const audio = audioRef.current;
    video.volume = videoVolume;
    video.muted = Boolean(audio) || videoMuted;
    if (audio) {
      audio.volume = videoVolume;
      audio.muted = videoMuted;
    }
  }, [original, videoVolume, videoMuted]);

  const playVideo = useCallback(() => controls.current?.play(), []);
  const pauseVideoPlayback = useCallback(() => controls.current?.pause(), []);
  const requestSeek = useCallback((time: number, immediate = false) => controls.current?.seek(time, immediate), []);

  return {
    videoRef, videoUrl: original, videoError, isVideoPlaying, isVideoWaiting, playVideo, pauseVideoPlayback,
    videoVolume, videoMuted, setVideoVolume, setVideoMuted,
    requestSeek, pendingSeek,
  };
};
