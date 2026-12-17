import { useEffect, useRef, useCallback, useState } from 'react';
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { PackedSplats, SparkRenderer, SplatMesh, SplatFileType } from '@sparkjsdev/spark';
import { useAppStore } from '@/store/useAppStore';
import {
  applyLodPresetToMesh,
  applyLodPresetToRenderer,
  deriveRadUrl,
  getLodPresetConfig,
  getSplatFileTypeFromFormat,
  hasLodComparisonData,
} from '@/constants/spark';
import { estimateOpeningView, getLocalBounds, lensFieldOfView } from '@/utils/viewerFraming';
import { createPreviewSchedule } from '@/utils/viewerRender';
import { createBackgroundPass } from '@/utils/viewerBackground';
import { createViewerCache, modelValidator } from '@/utils/viewerCache';
import { loadPreviewPly } from '@/utils/viewerPly';
import { DEFAULT_CAMERA_CONFIG } from '@/utils/camera';
import {
  applyRevealEffectToMesh,
  createRevealEffectRuntime,
  isRevealEffectEnabled,
  syncRevealEffectSelection,
  type RevealEffectId,
  updateRevealEffectPlayback,
} from '@/utils/viewerRevealEffects';
import {
  composeViewerModelQuaternion,
  getBoundsCameraView,
  getReconstructionCameraView,
  getViewerModelLoadKey,
  isViewerLoadCurrent,
} from '@/utils/viewerRuntime';
import { resolveViewerOrientation } from '@/utils/viewerOrientation';
import type {
  ViewerOrientationMode,
  ViewerOrientationReason,
} from '@/types';
import { useKeyboard } from './useKeyboard';
import { useGyroscope } from './useGyroscope';
import { useJoystick } from './useJoystick';
import { useXR } from './useXR';

// Inject focus-ring CSS animation once
let focusRingStyleInjected = false;
const missingRadCache = new Set<string>();
const DEBUG_UPDATE_INTERVAL_MS = 250;

type ViewerFramingMode =
  | 'default'
  | 'image-camera'
  | 'subject-centered'
  | 'reconstruction-camera'
  | 'bounds-centered'
  | 'bounds-default'
  | 'bounds-unavailable';

type VectorTuple = [number, number, number];

type ControlsLimitConfig = typeof DEFAULT_CAMERA_CONFIG.limits;

export interface ViewerDebugInfo {
  framingMode: ViewerFramingMode;
  orientation: {
    mode: ViewerOrientationMode;
    reason: ViewerOrientationReason;
  };
  camera: {
    position: VectorTuple;
    rotationDeg: VectorTuple;
    up: VectorTuple;
    forward: VectorTuple;
  };
  controls: {
    target: VectorTuple;
    distance: number;
    orbitAzimuthDeg: number;
    orbitPolarDeg: number;
  };
  model: {
    position: VectorTuple | null;
    rotationDeg: VectorTuple | null;
    scale: VectorTuple | null;
    right: VectorTuple | null;
    up: VectorTuple | null;
    forward: VectorTuple | null;
  };
  bounds: {
    center: VectorTuple;
    size: VectorTuple;
    targetDelta: VectorTuple;
    targetDistance: number;
  } | null;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function isNotFoundError(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  return /\b404\b/i.test(error.message) || /\bnot found\b/i.test(error.message);
}

function toVectorTuple(vector: THREE.Vector3): VectorTuple {
  return [vector.x, vector.y, vector.z];
}

function toEulerDegreesTuple(euler: THREE.Euler): VectorTuple {
  return [
    THREE.MathUtils.radToDeg(euler.x),
    THREE.MathUtils.radToDeg(euler.y),
    THREE.MathUtils.radToDeg(euler.z),
  ];
}

function isFiniteBox(box: THREE.Box3): boolean {
  return [
    box.min.x,
    box.min.y,
    box.min.z,
    box.max.x,
    box.max.y,
    box.max.z,
  ].every(Number.isFinite);
}

function getSplatWorldBoundingBox(splatMesh: SplatMesh): THREE.Box3 | null {
  if (typeof splatMesh.getBoundingBox !== 'function') {
    return null;
  }

  if (!splatMesh.packedSplats && !splatMesh.extSplats) {
    return null;
  }

  const bbox = getLocalBounds(splatMesh);
  if (!bbox) return null;
  splatMesh.updateMatrixWorld(true);
  bbox.applyMatrix4(splatMesh.matrixWorld);

  if (bbox.isEmpty() || !isFiniteBox(bbox)) {
    return null;
  }

  return bbox;
}

function getControlsLimitConfig(
  limitsEnabled: boolean,
): ControlsLimitConfig {
  return limitsEnabled ? DEFAULT_CAMERA_CONFIG.limits : DEFAULT_CAMERA_CONFIG.freeMode;
}

function applyControlLimits(
  controls: OrbitControls,
  limitsEnabled: boolean,
  openingOffset?: THREE.Vector3,
): void {
  const config = getControlsLimitConfig(limitsEnabled);

  controls.minAzimuthAngle = config.minAzimuth;
  controls.maxAzimuthAngle = config.maxAzimuth;
  controls.minPolarAngle = config.minPolar;
  controls.maxPolarAngle = config.maxPolar;
  if (limitsEnabled && openingOffset && openingOffset.lengthSq() > 0) {
    // The registered pose is still reachable after toggling front-view limits.
    const orbit = new THREE.Spherical().setFromVector3(openingOffset);
    controls.minAzimuthAngle = Math.max(-Math.PI, Math.min(config.minAzimuth, orbit.theta - 0.01));
    controls.maxAzimuthAngle = Math.min(Math.PI, Math.max(config.maxAzimuth, orbit.theta + 0.01));
    controls.minPolarAngle = Math.min(config.minPolar, orbit.phi - 0.01);
    controls.maxPolarAngle = Math.max(config.maxPolar, orbit.phi + 0.01);
  }
}

function applySplatTransform(
  splatMesh: SplatMesh,
  transform: {
    positionX: number;
    positionY: number;
    positionZ: number;
    rotationX: number;
    rotationY: number;
    rotationZ: number;
    scale: number;
  },
  orientationMode: ViewerOrientationMode,
): void {
  splatMesh.position.set(
    transform.positionX,
    transform.positionY,
    transform.positionZ,
  );
  splatMesh.quaternion.copy(composeViewerModelQuaternion(transform, orientationMode));
  splatMesh.scale.setScalar(Math.max(0.05, transform.scale));
  splatMesh.updateMatrixWorld(true);
}

function injectFocusRingStyle() {
  if (focusRingStyleInjected) return;
  focusRingStyleInjected = true;
  const style = document.createElement('style');
  style.textContent = `
    @keyframes spark-focus-ring {
      0%   { width: 0; height: 0; opacity: 0; border-width: 2.5px; }
      15%  { opacity: 0.95; }
      40%  { width: 36px; height: 36px; opacity: 0.8; border-width: 2px; }
      100% { width: 48px; height: 48px; opacity: 0; border-width: 1px; }
    }
    .spark-focus-ring {
      position: absolute;
      pointer-events: none;
      border: 2px solid rgba(255, 255, 255, 0.92);
      border-radius: 50%;
      transform: translate(-50%, -50%);
      box-shadow: 0 0 12px 2px rgba(255, 255, 255, 0.35),
                  0 0 4px rgba(255, 255, 255, 0.15);
      z-index: 50;
      animation: spark-focus-ring 500ms cubic-bezier(0.22, 1, 0.36, 1) forwards;
      will-change: width, height, opacity;
    }
  `;
  document.head.appendChild(style);
}

/** Show a focus ring indicator at the given position inside a container */
function showFocusRing(x: number, y: number, container: HTMLElement) {
  injectFocusRingStyle();
  const ring = document.createElement('div');
  ring.className = 'spark-focus-ring';
  ring.style.left = `${x}px`;
  ring.style.top = `${y}px`;
  container.appendChild(ring);
  ring.addEventListener('animationend', () => ring.remove(), { once: true });
}

/**
 * Viewer infrastructure exposed to child hooks via viewerRef.
 * Child hooks access: viewerRef.current.camera, .controls, .renderer, etc.
 */
export interface ViewerContext {
  disposed?: boolean;
  editorActive?: boolean;
  animationActive?: boolean;
  animationExporting?: boolean;
  cameraPlayback?: (now: number) => void;
  cameraOverview?: { camera: THREE.PerspectiveCamera; controls: OrbitControls; update: () => void };
  camera: THREE.PerspectiveCamera;
  controls: OrbitControls;
  renderer: THREE.WebGLRenderer;
  scene: THREE.Scene;
  sparkRenderer: SparkRenderer;
  splatMesh: SplatMesh | null;
  debugBounds: THREE.Box3 | null;
  lastFramingMode: ViewerFramingMode;
  orientationMode: ViewerOrientationMode;
  orientationReason: ViewerOrientationReason;
  loadGeneration: number;
  modelLoadKey: string | null;
  openingOffset?: THREE.Vector3;
}

interface UseViewerOptions {
  revealEffect: RevealEffectId;
  replayToken: number;
  cache?: ReturnType<typeof createViewerCache>;
}

export const useViewer = (
  containerRef: React.RefObject<HTMLDivElement | null>,
  { revealEffect, replayToken, cache }: UseViewerOptions,
) => {
  const viewerRef = useRef<ViewerContext | null>(null);
  const [decodedCache] = useState(() => cache ?? createViewerCache());
  const revealEffectRuntimeRef = useRef(createRevealEffectRuntime());
  const cameraAction = useRef(0);
  const initialFov = useRef(DEFAULT_CAMERA_CONFIG.fov);
  const lensRef = useRef({ focal: 1, perspective: 1 });
  const [lens, setLens] = useState(lensRef.current);
  const adjustLens = useCallback((patch: Partial<typeof lensRef.current>) => {
    const ctx = viewerRef.current;
    if (!ctx?.splatMesh || ctx.editorActive || ctx.animationActive || ctx.renderer.xr.isPresenting) return;
    cameraAction.current++;
    const { camera, controls } = ctx;
    const current = lensRef.current;
    const next = { ...current, ...patch };
    if (next.perspective !== current.perspective) {
      const distance = controls.getDistance();
      if (distance <= 0) return;
      const desired = clamp(distance * next.perspective / current.perspective,
        controls.minDistance, controls.maxDistance);
      camera.position.sub(controls.target).setLength(desired).add(controls.target);
      next.perspective = current.perspective * desired / distance;
    }
    camera.fov = lensFieldOfView(initialFov.current, next.focal * next.perspective);
    camera.updateProjectionMatrix();
    controls.update();
    lensRef.current = next;
    setLens(next);
  }, []);
  const lastDebugUpdateRef = useRef(0);
  const modelLoadGenerationRef = useRef(0);
  const activeModelLoadingGenerationRef = useRef<number | null>(null);
  const {
    setLoading,
    resetLoadingProgress,
    setLoadingProgress,
    isLimitsOn,
    setCanCompareLod,
    setUsedRadLastLoad,
  } = useAppStore();
  const currentModelDescriptor = useAppStore((state) => state.currentModelDescriptor);
  const currentModelReloadToken = useAppStore((state) => state.currentModelReloadToken);
  const currentModelUrl = currentModelDescriptor?.url ?? null;
  const currentModelFormat = currentModelDescriptor?.format ?? null;
  const currentModelSize = currentModelDescriptor?.size ?? null;
  const currentModelSourceMediaType = currentModelDescriptor?.sourceMediaType ?? null;
  const currentModelOrientationHint = currentModelDescriptor?.viewerOrientation ?? null;
  const currentModelLoadKey = getViewerModelLoadKey(currentModelDescriptor);
  const [isViewerReady, setIsViewerReady] = useState(false);
  const [debugInfo, setDebugInfo] = useState<ViewerDebugInfo | null>(null);

  const refreshDebugBounds = useCallback((ctx: ViewerContext): THREE.Box3 | null => {
    if (!ctx.splatMesh) {
      ctx.debugBounds = null;
      return null;
    }

    ctx.debugBounds = getSplatWorldBoundingBox(ctx.splatMesh);
    return ctx.debugBounds;
  }, []);

  const getViewerDebugInfo = useCallback((ctx: ViewerContext): ViewerDebugInfo => {
    const cameraPosition = ctx.camera.position.clone();
    const cameraEuler = new THREE.Euler().setFromQuaternion(ctx.camera.quaternion, 'XYZ');
    const cameraForward = new THREE.Vector3();
    ctx.camera.getWorldDirection(cameraForward);

    const target = ctx.controls.target.clone();
    const cameraOffset = cameraPosition.clone().sub(target);
    const spherical = new THREE.Spherical().setFromVector3(cameraOffset);
    const bounds = ctx.debugBounds;
    const boundsCenter = bounds?.getCenter(new THREE.Vector3()) ?? null;
    const boundsSize = bounds?.getSize(new THREE.Vector3()) ?? null;
    const boundsTargetDelta = boundsCenter ? boundsCenter.clone().sub(target) : null;

    let modelPosition: THREE.Vector3 | null = null;
    let modelRotationDeg: VectorTuple | null = null;
    let modelScale: THREE.Vector3 | null = null;
    let modelRight: THREE.Vector3 | null = null;
    let modelUp: THREE.Vector3 | null = null;
    let modelForward: THREE.Vector3 | null = null;

    if (ctx.splatMesh) {
      ctx.splatMesh.updateMatrixWorld(true);
      const modelQuaternion = new THREE.Quaternion();
      modelPosition = ctx.splatMesh.getWorldPosition(new THREE.Vector3());
      modelScale = ctx.splatMesh.getWorldScale(new THREE.Vector3());
      ctx.splatMesh.getWorldQuaternion(modelQuaternion);
      modelRotationDeg = toEulerDegreesTuple(
        new THREE.Euler().setFromQuaternion(modelQuaternion, 'XYZ'),
      );
      modelRight = new THREE.Vector3(1, 0, 0).applyQuaternion(modelQuaternion).normalize();
      modelUp = new THREE.Vector3(0, 1, 0).applyQuaternion(modelQuaternion).normalize();
      modelForward = new THREE.Vector3(0, 0, -1).applyQuaternion(modelQuaternion).normalize();
    }

    return {
      framingMode: ctx.lastFramingMode,
      orientation: {
        mode: ctx.orientationMode,
        reason: ctx.orientationReason,
      },
      camera: {
        position: toVectorTuple(cameraPosition),
        rotationDeg: toEulerDegreesTuple(cameraEuler),
        up: toVectorTuple(ctx.camera.up),
        forward: toVectorTuple(cameraForward),
      },
      controls: {
        target: toVectorTuple(target),
        distance: spherical.radius,
        orbitAzimuthDeg: THREE.MathUtils.radToDeg(ctx.controls.getAzimuthalAngle()),
        orbitPolarDeg: THREE.MathUtils.radToDeg(ctx.controls.getPolarAngle()),
      },
      model: {
        position: modelPosition ? toVectorTuple(modelPosition) : null,
        rotationDeg: modelRotationDeg,
        scale: modelScale ? toVectorTuple(modelScale) : null,
        right: modelRight ? toVectorTuple(modelRight) : null,
        up: modelUp ? toVectorTuple(modelUp) : null,
        forward: modelForward ? toVectorTuple(modelForward) : null,
      },
      bounds: bounds && boundsCenter && boundsSize && boundsTargetDelta
        ? {
          center: toVectorTuple(boundsCenter),
          size: toVectorTuple(boundsSize),
          targetDelta: toVectorTuple(boundsTargetDelta),
          targetDistance: boundsTargetDelta.length(),
        }
        : null,
    };
  }, []);

  const applyCurrentLodSettings = useCallback(() => {
    const ctx = viewerRef.current;
    if (!ctx) return;

    const state = useAppStore.getState();
    const preset = getLodPresetConfig(state.lodPreset);
    const quality = state.viewerQualityApplied;
    const lodEnabled = state.isLodEnabled && quality.lodEnabled;
    const effectivePreset = {
      ...preset,
      lodSplatScale: clamp(quality.lodScale, 0.2, 3.0),
      coneFoveate: clamp(quality.coneFoveate, 0, 1),
      behindFoveate: clamp(quality.behindFoveate, 0, 1),
    };

    ctx.sparkRenderer.enableLod = lodEnabled;
    applyLodPresetToRenderer(ctx.sparkRenderer, effectivePreset);

    if (ctx.splatMesh) {
      applyLodPresetToMesh(ctx.splatMesh, effectivePreset);
      ctx.splatMesh.enableLod = lodEnabled && state.lodCompareMode === 'lod';
    }

    ctx.sparkRenderer.sortDirty = true;
  }, []);

  const applyCurrentTransformSettings = useCallback(() => {
    const ctx = viewerRef.current;
    if (!ctx?.splatMesh) return;
    if (ctx.renderer.xr.isPresenting) return;

    const state = useAppStore.getState();
    if (ctx.modelLoadKey !== getViewerModelLoadKey(state.currentModelDescriptor)) return;

    const transform = state.viewerTransformApplied;
    applySplatTransform(ctx.splatMesh, transform, ctx.orientationMode);
    refreshDebugBounds(ctx);
    ctx.sparkRenderer.sortDirty = true;
  }, [refreshDebugBounds]);

  const applyCurrentInteractionSettings = useCallback(() => {
    const ctx = viewerRef.current;
    if (!ctx) return;

    const interaction = useAppStore.getState().viewerInteractionApplied;
    const reverseDirection = interaction.reversePointerDirection ? -1 : 1;
    const reverseSlide = interaction.reversePointerSlide ? -1 : 1;
    const currentZoomMagnitude = Math.max(
      0.01,
      Math.abs(ctx.controls.zoomSpeed || DEFAULT_CAMERA_CONFIG.zoomSpeed),
    );

    ctx.controls.rotateSpeed = Math.abs(DEFAULT_CAMERA_CONFIG.rotateSpeed) * reverseDirection;
    ctx.controls.panSpeed = Math.abs(DEFAULT_CAMERA_CONFIG.panSpeed) * reverseSlide;
    ctx.controls.zoomSpeed = currentZoomMagnitude * reverseDirection;
  }, []);

  // ── Reset Camera (defined early so child hooks can reference it) ────
  const resetCamera = useCallback((animated = true, fromAnimation = false) => {
    if (viewerRef.current?.animationExporting || (viewerRef.current?.animationActive && !fromAnimation)) return;
    const ctx = viewerRef.current;
    if (!ctx) return;

    const activeCtx = ctx;
    const c = activeCtx.controls;
    const action = ++cameraAction.current;
    const resetLoadGeneration = activeCtx.loadGeneration;
    const resetModelLoadKey = activeCtx.modelLoadKey;
    const isCurrentReset = () => isViewerLoadCurrent({
      cancelled: false,
      generation: resetLoadGeneration,
      activeGeneration: modelLoadGenerationRef.current,
      context: activeCtx,
      activeContext: viewerRef.current,
    })
      && cameraAction.current === action
      && activeCtx.loadGeneration === resetLoadGeneration
      && !activeCtx.editorActive
      && (!activeCtx.animationActive || fromAnimation)
      && getViewerModelLoadKey(
        useAppStore.getState().currentModelDescriptor,
      ) === resetModelLoadKey;

    if (!isCurrentReset()) return;

    const model = useAppStore.getState().currentModelDescriptor;
    let targetPos = new THREE.Vector3(...DEFAULT_CAMERA_CONFIG.initialPosition);
    const targetLookAt = targetPos.clone();
    targetLookAt.z -= DEFAULT_CAMERA_CONFIG.orbitTargetOffset || 1.5;
    const targetUp = new THREE.Vector3(...DEFAULT_CAMERA_CONFIG.cameraUp);
    activeCtx.splatMesh?.updateMatrixWorld(true);
    const reconstructionView = activeCtx.splatMesh && !activeCtx.renderer.xr.isPresenting
      ? getReconstructionCameraView(
        model?.viewerCamera,
        activeCtx.splatMesh.matrixWorld,
        activeCtx.camera.aspect,
      ) : null;
    const sampledView = !reconstructionView && activeCtx.splatMesh && !activeCtx.renderer.xr.isPresenting
      ? estimateOpeningView(activeCtx.splatMesh, activeCtx.camera.aspect, activeCtx.orientationMode,
        !model?.sourceMediaType || model.sourceMediaType === 'image')
      : null;
    const opening = reconstructionView ?? sampledView;
    initialFov.current = opening?.fov ?? DEFAULT_CAMERA_CONFIG.fov;
    lensRef.current = { focal: 1, perspective: 1 };
    setLens(lensRef.current);
    activeCtx.camera.fov = initialFov.current;

    activeCtx.lastFramingMode = 'default';

    if (
      !opening && activeCtx.splatMesh &&
      !activeCtx.renderer.xr.isPresenting
    ) {
      activeCtx.lastFramingMode = 'bounds-unavailable';
      if (typeof activeCtx.splatMesh.getBoundingBox === 'function') {
        try {
          const bounds = activeCtx.debugBounds ?? refreshDebugBounds(activeCtx);
          if (bounds) {
            const view = getBoundsCameraView(
              bounds,
              activeCtx.camera,
              model,
              activeCtx.orientationMode,
              DEFAULT_CAMERA_CONFIG,
            );
            targetPos = view.position;
            targetLookAt.copy(view.target);
            activeCtx.lastFramingMode = view.mode;
          }
        } catch (error) {
          console.warn('[Viewer] Bounding box unavailable, using default reset offset:', error);
        }
      }
    }

    if (opening) {
      targetPos = opening.position;
      targetLookAt.copy(opening.target);
      targetUp.copy(opening.up);
      activeCtx.lastFramingMode = sampledView?.mode ?? 'reconstruction-camera';
    }

    // Flush orbit inertia before restoring a pose, especially after switching assets.
    const damping = c.enableDamping;
    c.enableDamping = false;
    c.update();
    c.enableDamping = damping;

    const startPos = c.object.position.clone();
    const startLookAt = c.target.clone();
    const startUp = c.object.up.clone();
    // Animation keeps its free camera limits; reset changes only the viewpoint.
    activeCtx.openingOffset = reconstructionView ? targetPos.clone().sub(targetLookAt) : undefined;
    if (!fromAnimation) applyControlLimits(c, useAppStore.getState().isLimitsOn, activeCtx.openingOffset);
    const distance = targetPos.distanceTo(targetLookAt);
    if (!fromAnimation) {
      c.minDistance = Math.max(1e-5, Math.min(DEFAULT_CAMERA_CONFIG.minDistance, distance * 0.01));
      c.maxDistance = Math.max(DEFAULT_CAMERA_CONFIG.maxDistance, distance * 10);
      const extent = activeCtx.debugBounds?.getSize(new THREE.Vector3()).length() ?? 0;
      activeCtx.camera.near = Math.min(DEFAULT_CAMERA_CONFIG.near, c.minDistance * 0.1);
      activeCtx.camera.far = Math.max(DEFAULT_CAMERA_CONFIG.far, extent * 2 + c.maxDistance);
    }
    activeCtx.camera.updateProjectionMatrix();

    const startTime = performance.now();
    const duration = DEFAULT_CAMERA_CONFIG.resetAnimationDuration;

    if (!animated) {
      c.object.position.copy(targetPos);
      c.target.copy(targetLookAt);
      c.object.up.copy(targetUp);
      c.update();
      setDebugInfo(getViewerDebugInfo(activeCtx));
      return;
    }

    function animate() {
      if (!isCurrentReset()) return;

      const now = performance.now();
      const progress = Math.min((now - startTime) / duration, 1);
      const ease = 1 - Math.pow(1 - progress, 3);

      c.object.position.lerpVectors(startPos, targetPos, ease);
      c.target.lerpVectors(startLookAt, targetLookAt, ease);
      c.object.up.lerpVectors(startUp, targetUp, ease).normalize();
      c.update();
      setDebugInfo(getViewerDebugInfo(activeCtx));

      if (progress < 1) {
        requestAnimationFrame(animate);
      }
    }

    requestAnimationFrame(animate);
  }, [getViewerDebugInfo, refreshDebugBounds]);

  // Child hooks — they read viewerRef.current.camera / .controls
  const { speedMode } = useKeyboard(viewerRef, resetCamera);
  const { handleToggle: toggleGyro, isSupported: isGyroSupported, indicatorBallRef } = useGyroscope({ viewerRef });
  const joystick = useJoystick({ viewerRef });
  const xr = useXR({ viewerRef });

  useEffect(() => {
    const runtime = revealEffectRuntimeRef.current;
    syncRevealEffectSelection(runtime, revealEffect, replayToken);

    const ctx = viewerRef.current;
    if (!ctx?.splatMesh) return;

    if (!isRevealEffectEnabled(revealEffect)) {
      if (ctx.splatMesh.objectModifiers?.includes(runtime.modifier)) {
        ctx.splatMesh.objectModifier = undefined;
        ctx.splatMesh.updateGenerator();
      }
    } else if (!ctx.splatMesh.objectModifiers?.includes(runtime.modifier)) {
      applyRevealEffectToMesh(runtime, ctx.splatMesh);
    }

    ctx.splatMesh.updateVersion();
    ctx.sparkRenderer.sortDirty = true;
  }, [replayToken, revealEffect]);

  // ── Initialize Three.js + Spark infrastructure ──────────────────────
  useEffect(() => {
    if (!containerRef.current) return;

    const container = containerRef.current;
    let isDisposed = false;

    const listeners = new AbortController();
    let background: ReturnType<typeof createBackgroundPass> | undefined;
    const initViewer = () => {
      if (isDisposed) return; // Prevent re-initialization if already disposed
      if (!containerRef.current) return; // Ensure container still exists

      const state = useAppStore.getState();
      const isHighFidelity = state.isHighFidelity;
      const preset = getLodPresetConfig(state.lodPreset);
      const quality = state.viewerQualityApplied;
      const lodEnabled = state.isLodEnabled && quality.lodEnabled;
      const effectivePreset = {
        ...preset,
        lodSplatScale: clamp(quality.lodScale, 0.2, 3.0),
        coneFoveate: clamp(quality.coneFoveate, 0, 1),
        behindFoveate: clamp(quality.behindFoveate, 0, 1),
      };

      try {
        // Scene
        const scene = new THREE.Scene();

        // Camera
        const { fov, near, far } = DEFAULT_CAMERA_CONFIG;
        const aspect = container.clientWidth / container.clientHeight || 1;
        const camera = new THREE.PerspectiveCamera(fov, aspect, near, far);
        camera.up.set(...DEFAULT_CAMERA_CONFIG.cameraUp); // Corrected typo from cameraCameraUp
        camera.position.set(...DEFAULT_CAMERA_CONFIG.initialPosition);

        // Renderer — antialias: false per Spark recommendation (splats don't benefit)
        const renderer = new THREE.WebGLRenderer({ antialias: false, alpha: true, powerPreference: 'high-performance' });

        // If High Fidelity is ON, use native device pixel ratio without capping to unleash max sharpness
        renderer.setPixelRatio(isHighFidelity ? window.devicePixelRatio : Math.min(window.devicePixelRatio, 2));

        renderer.setSize(container.clientWidth, container.clientHeight);
        container.appendChild(renderer.domElement);

        // OrbitControls
        const controls = new OrbitControls(camera, renderer.domElement);
        // Apply settings directly
        controls.mouseButtons = {
          LEFT: THREE.MOUSE.ROTATE,
          MIDDLE: THREE.MOUSE.DOLLY,
          RIGHT: THREE.MOUSE.PAN,
        };
        controls.touches = {
          ONE: THREE.TOUCH.ROTATE,
          TWO: THREE.TOUCH.DOLLY_PAN,
        };
        controls.enableDamping = true;
        controls.dampingFactor = 0.05;
        controls.addEventListener('start', () => { cameraAction.current++; });
        controls.maxDistance = DEFAULT_CAMERA_CONFIG.maxDistance;
        controls.maxPolarAngle = 180 * THREE.MathUtils.DEG2RAD; // 180deg

        // SparkRenderer — must be explicitly added to scene (Spark 2.0)
        // When High Fidelity is ON, set blurAmount and preBlurAmount to 0 to remove forced anti-aliasing
        const sparkRenderer = new SparkRenderer({
          renderer,
          ...(isHighFidelity ? { blurAmount: 0, preBlurAmount: 0 } : {}),
          enableLod: lodEnabled,
          lodSplatScale: effectivePreset.lodSplatScale,
          lodRenderScale: effectivePreset.lodRenderScale,
          behindFoveate: effectivePreset.behindFoveate,
          coneFov0: effectivePreset.coneFov0,
          coneFov: effectivePreset.coneFov,
          coneFoveate: effectivePreset.coneFoveate,
        });
        scene.add(sparkRenderer);
        const pass = createBackgroundPass(sparkRenderer);
        background = pass;
        const shouldRender = createPreviewSchedule(sparkRenderer, (mesh, eye, canMeasure, prepare) =>
          pass.select(viewerRef.current?.orientationMode === 'y-front' ? mesh : null, eye, canMeasure, prepare));

        // Render loop
        renderer.setAnimationLoop(() => {
          const now = performance.now();
          if (viewerRef.current?.animationExporting) return;
          const activeMesh = viewerRef.current?.splatMesh;
          if (
            activeMesh
            && isRevealEffectEnabled(revealEffectRuntimeRef.current.activeEffect)
          ) {
            const revealUpdated = updateRevealEffectPlayback(revealEffectRuntimeRef.current, now);
            if (revealUpdated) {
              activeMesh.updateVersion();
            }
          }
          const overview = viewerRef.current?.cameraOverview;
          if (viewerRef.current?.cameraPlayback) viewerRef.current.cameraPlayback(now);
          else if (!overview) controls.update();
          if (overview) { overview.controls.update(); overview.update(); }

          const activeContext = viewerRef.current;
          const state = useAppStore.getState();
          if (
            activeContext && state.quickControlsOpen
            && now - lastDebugUpdateRef.current >= DEBUG_UPDATE_INTERVAL_MS
            && activeContext.modelLoadKey === getViewerModelLoadKey(state.currentModelDescriptor)
          ) {
            lastDebugUpdateRef.current = now;
            setDebugInfo(getViewerDebugInfo(activeContext));
          }

          const continuous = Boolean(overview || activeContext?.editorActive || activeContext?.animationActive
            || renderer.xr.isPresenting || state.isLodEnabled || state.usedRadLastLoad);
          if (shouldRender(now, camera, activeMesh ?? null, state.isHighFidelity ? 'detail' : state.quickPresetMode,
            continuous, renderer.domElement.width, renderer.domElement.height)) {
            pass.render(scene, overview?.camera ?? camera);
          }
        });

        // ── Click-to-focus: raycast on click → orbit around hit point ──
        const raycaster = new THREE.Raycaster();
        const ndcCoord = new THREE.Vector2();
        let pointerDownPos = { x: 0, y: 0 };

        const onPointerDown = (e: PointerEvent) => {
          pointerDownPos = { x: e.clientX, y: e.clientY };
        };

        const onPointerUp = (e: PointerEvent) => {
          if (viewerRef.current?.editorActive || viewerRef.current?.animationActive) return;
          // Only treat as click if pointer didn't move (not drag)
          const dx = e.clientX - pointerDownPos.x;
          const dy = e.clientY - pointerDownPos.y;
          if (dx * dx + dy * dy > 9) return; // 3px threshold

          const ctx = viewerRef.current;
          if (!ctx?.splatMesh) return;
          const focusAction = ++cameraAction.current;
          const focusLoadGeneration = ctx.loadGeneration;
          const focusModelLoadKey = ctx.modelLoadKey;
          const isCurrentFocus = () => isViewerLoadCurrent({
            cancelled: false,
            generation: focusLoadGeneration,
            activeGeneration: modelLoadGenerationRef.current,
            context: ctx,
            activeContext: viewerRef.current,
          })
            && cameraAction.current === focusAction
            && ctx.loadGeneration === focusLoadGeneration
            && !ctx.editorActive
            && !ctx.animationActive
            && getViewerModelLoadKey(
              useAppStore.getState().currentModelDescriptor,
            ) === focusModelLoadKey;
          if (!isCurrentFocus()) return;

          const rect = renderer.domElement.getBoundingClientRect();
          ndcCoord.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
          ndcCoord.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;

          raycaster.setFromCamera(ndcCoord, camera);
          const hits = raycaster.intersectObject(ctx.splatMesh);
          if (hits.length === 0) return;

          // Smooth animate controls.target to the hit point
          const hitPoint = hits[0].point.clone();
          const startTarget = controls.target.clone();
          const startTime = performance.now();
          const dist = startTarget.distanceTo(hitPoint);
          // Duration scales with distance: 300–600ms
          const duration = Math.min(600, Math.max(300, dist * 400));

          function animateFocus() {
            if (!isCurrentFocus()) return;

            const elapsed = performance.now() - startTime;
            const t = Math.min(elapsed / duration, 1);
            // Exponential ease-out: fast start, very smooth deceleration
            const ease = 1 - Math.pow(1 - t, 4);
            controls.target.lerpVectors(startTarget, hitPoint, ease);
            controls.update();
            if (t < 1) requestAnimationFrame(animateFocus);
          }
          requestAnimationFrame(animateFocus);

          // Show focus ring indicator at click position
          showFocusRing(e.clientX - rect.left, e.clientY - rect.top, container);
        };

        renderer.domElement.addEventListener('pointerdown', onPointerDown, { signal: listeners.signal });
        renderer.domElement.addEventListener('pointerup', onPointerUp, { signal: listeners.signal });

        viewerRef.current = {
          camera,
          controls,
          renderer,
          scene,
          sparkRenderer,
          splatMesh: null,
          debugBounds: null,
          lastFramingMode: 'default',
          orientationMode: 'default',
          orientationReason: 'unknown-fallback',
          loadGeneration: modelLoadGenerationRef.current,
          modelLoadKey: null,
        };
        applyCurrentInteractionSettings();
        setIsViewerReady(true);
      } catch (error) {
        console.error('[Viewer] Failed to initialize:', error);
      }
    };

    // Resize handler — ResizeObserver catches sidebar collapse, window resize, fullscreen, etc.
    const resizeObserver = new ResizeObserver(() => {
      const ctx = viewerRef.current;
      if (!ctx) return;
      if (ctx.renderer.xr.isPresenting) return;
      if (ctx.animationExporting) return;
      requestAnimationFrame(() => {
        if (ctx.animationExporting || viewerRef.current !== ctx) return;
        const w = container.clientWidth;
        const h = container.clientHeight;
        if (w === 0 || h === 0) return;
        ctx.camera.aspect = w / h;
        if (ctx.cameraOverview) {
          ctx.cameraOverview.camera.aspect = w / h;
          ctx.cameraOverview.camera.updateProjectionMatrix();
        }
        if (!ctx.animationActive && !ctx.editorActive && ctx.splatMesh) {
          const view = ctx.lastFramingMode === 'image-camera'
            ? estimateOpeningView(ctx.splatMesh, ctx.camera.aspect, ctx.orientationMode, true)
            : getReconstructionCameraView(useAppStore.getState().currentModelDescriptor?.viewerCamera,
              ctx.splatMesh.matrixWorld, ctx.camera.aspect);
          if (view) {
            initialFov.current = view.fov;
            ctx.camera.fov = lensFieldOfView(view.fov, lensRef.current.focal * lensRef.current.perspective);
          }
        }
        ctx.camera.updateProjectionMatrix();
        ctx.renderer.setSize(w, h);
        ctx.sparkRenderer.setDirty();
      });
    });
    resizeObserver.observe(container);

    // Switching fidelity should not re-fetch or decode the model.
    let lastHF = useAppStore.getState().isHighFidelity;
    const unsubscribeHF = useAppStore.subscribe((state) => {
      const newHF = state.isHighFidelity;
      if (newHF !== lastHF) {
        lastHF = newHF;
        const ctx = viewerRef.current;
        if (ctx && !ctx.renderer.xr.isPresenting) {
          ctx.renderer.setPixelRatio(newHF ? window.devicePixelRatio : Math.min(window.devicePixelRatio, 2));
          ctx.sparkRenderer.blurAmount = newHF ? 0 : 0.3;
          ctx.sparkRenderer.preBlurAmount = 0;
          ctx.sparkRenderer.setDirty();
        }
      }
    }
    );

    const getLodSignature = () => {
      const state = useAppStore.getState();
      return [
        state.isLodEnabled,
        state.lodPreset,
        state.lodCompareMode,
        state.viewerQualityApplied.lodEnabled,
        state.viewerQualityApplied.lodScale,
        state.viewerQualityApplied.coneFoveate,
        state.viewerQualityApplied.behindFoveate,
      ].join('|');
    };

    const getTransformSignature = () => {
      const state = useAppStore.getState();
      return [
        state.viewerTransformApplied.positionX,
        state.viewerTransformApplied.positionY,
        state.viewerTransformApplied.positionZ,
        state.viewerTransformApplied.rotationX,
        state.viewerTransformApplied.rotationY,
        state.viewerTransformApplied.rotationZ,
        state.viewerTransformApplied.scale,
      ].join('|');
    };

    const getInteractionSignature = () => {
      const state = useAppStore.getState();
      return [
        state.viewerInteractionApplied.reversePointerDirection,
        state.viewerInteractionApplied.reversePointerSlide,
      ].join('|');
    };

    let lodSignature = getLodSignature();
    let transformSignature = getTransformSignature();
    let interactionSignature = getInteractionSignature();

    const unsubscribeLod = useAppStore.subscribe(() => {
      const nextSignature = getLodSignature();
      if (nextSignature === lodSignature) return;
      lodSignature = nextSignature;
      applyCurrentLodSettings();
    });

    const unsubscribeTransform = useAppStore.subscribe(() => {
      const nextSignature = getTransformSignature();
      if (nextSignature === transformSignature) return;
      transformSignature = nextSignature;
      applyCurrentTransformSettings();
    });

    const unsubscribeInteraction = useAppStore.subscribe(() => {
      const nextSignature = getInteractionSignature();
      if (nextSignature === interactionSignature) return;
      interactionSignature = nextSignature;
      applyCurrentInteractionSettings();
    });

    // Initial viewer setup
    initViewer();

    return () => {
      isDisposed = true;
      unsubscribeHF();
      unsubscribeLod();
      unsubscribeTransform();
      unsubscribeInteraction();
      resizeObserver.disconnect();
      listeners.abort();
      background?.dispose();

      const ctx = viewerRef.current;
      if (ctx) {
        ctx.disposed = true;
        ctx.renderer.setAnimationLoop(null);
        if (ctx.splatMesh) decodedCache.release(ctx.splatMesh);
        ctx.scene.remove(ctx.sparkRenderer);
        ctx.sparkRenderer.dispose();
        ctx.sparkRenderer.geometry?.dispose();
        ctx.sparkRenderer.material?.dispose();
        ctx.controls.dispose();
        ctx.renderer.dispose();
        ctx.renderer.domElement.remove();
      }
      viewerRef.current = null;
      setIsViewerReady(false);
      setCanCompareLod(false);
      setUsedRadLastLoad(false);
      setDebugInfo(null);
    };
  }, [
    containerRef,
    applyCurrentInteractionSettings,
    decodedCache,
    applyCurrentLodSettings,
    applyCurrentTransformSettings,
    getViewerDebugInfo,
    setCanCompareLod,
    setUsedRadLastLoad,
  ]);

  // ── Load Model ──────────────────────────────────────────────────────
  useEffect(() => {
    // initViewer assigns the ref before the first ready-state render. Starting
    // a load in both effects would fetch and decode the same file twice.
    if (!isViewerReady) return;
    const loadGeneration = modelLoadGenerationRef.current + 1;
    modelLoadGenerationRef.current = loadGeneration;
    const ctx = viewerRef.current;

    if (!ctx || !currentModelDescriptor || !currentModelUrl) {
      if (ctx) {
        if (ctx.splatMesh) {
          ctx.scene.remove(ctx.splatMesh);
          ctx.sparkRenderer.clearSplats();
          decodedCache.release(ctx.splatMesh);
          ctx.splatMesh = null;
        }
        ctx.debugBounds = null;
        ctx.lastFramingMode = 'default';
        ctx.orientationMode = 'default';
        ctx.orientationReason = 'unknown-fallback';
        ctx.loadGeneration = loadGeneration;
        ctx.modelLoadKey = null;
      }

      setCanCompareLod(false);
      setUsedRadLastLoad(false);
      setDebugInfo(null);
      if (
        !currentModelDescriptor
        && activeModelLoadingGenerationRef.current !== null
      ) {
        activeModelLoadingGenerationRef.current = null;
        resetLoadingProgress();
        setLoading(false);
      }
      return;
    }

    let cancelled = false;
    const controller = new AbortController();
    const isCurrentLoad = () => isViewerLoadCurrent({
      cancelled,
      generation: loadGeneration,
      activeGeneration: modelLoadGenerationRef.current,
      context: ctx,
      activeContext: viewerRef.current,
    })
      && ctx.loadGeneration === loadGeneration
      && getViewerModelLoadKey(
        useAppStore.getState().currentModelDescriptor,
      ) === currentModelLoadKey;
    const resolvedOrientation = resolveViewerOrientation({
      source: currentModelDescriptor?.source,
      viewerOrientation: currentModelOrientationHint,
      sourceMediaType: currentModelSourceMediaType,
    });

    ctx.loadGeneration = loadGeneration;
    ctx.orientationMode = resolvedOrientation.mode;
    ctx.orientationReason = resolvedOrientation.reason;
    ctx.lastFramingMode = 'bounds-unavailable';
    ctx.debugBounds = null;
    ctx.modelLoadKey = currentModelLoadKey;
    setDebugInfo(null);

    const cacheKey = JSON.stringify([currentModelLoadKey, currentModelReloadToken]);
    const cached = decodedCache.take(cacheKey);
    if (ctx.splatMesh) {
      ctx.scene.remove(ctx.splatMesh);
      ctx.sparkRenderer.clearSplats();
      decodedCache.release(ctx.splatMesh);
      ctx.splatMesh = null;
    }

    const load = async () => {
      activeModelLoadingGenerationRef.current = loadGeneration;
      resetLoadingProgress();
      setLoading(true, 'Loading Scene...');

      try {
        const state = useAppStore.getState();
        const preset = getLodPresetConfig(state.lodPreset);
        const quality = state.viewerQualityApplied;
        const lodEnabled = state.isLodEnabled && quality.lodEnabled;
        const effectivePreset = {
          ...preset,
          lodSplatScale: clamp(quality.lodScale, 0.2, 3.0),
          coneFoveate: clamp(quality.coneFoveate, 0, 1),
          behindFoveate: clamp(quality.behindFoveate, 0, 1),
        };
        const fallbackFileType = getSplatFileTypeFromFormat(currentModelFormat);

        const createSplatMesh = async ({
          url,
          fileType,
          paged,
        }: {
          url: string;
          fileType?: SplatFileType;
          paged?: boolean;
        }) => {
          const handleProgress = (event: Pick<ProgressEvent, 'loaded' | 'total'>) => {
            if (!isCurrentLoad() || !Number.isFinite(event.loaded) || event.loaded <= 0) {
              return;
            }

            const reportedTotal = Number.isFinite(event.total) && event.total > 0
              ? event.total
              : null;
            const knownSourceSize = url === currentModelUrl ? currentModelSize : null;
            const total = reportedTotal ?? knownSourceSize;
            if (!total || total <= 0) {
              return;
            }

            const ratio = Math.min(1, Math.max(0, event.loaded / total));
            setLoadingProgress(Math.min(95, ratio * 95));
          };

          const cacheable = !lodEnabled && !paged && url === currentModelUrl && url.startsWith('/files/')
            && (fileType === SplatFileType.PLY || fileType === SplatFileType.SPZ);
          const tag = cacheable ? modelValidator(url, currentModelSize) : null;
          const validated = cached && tag && await tag;
          const data = validated && cached && validated === await cached.tag ? cached.data : null;
          if (!isCurrentLoad()) throw new DOMException('Cancelled', 'AbortError');
          let packed = data ? new PackedSplats(data) : null;
          if (!packed && cacheable && fileType === SplatFileType.PLY && currentModelSize
            && resolvedOrientation.mode === 'y-front') {
            // An unfamiliar header or decoder failure falls back to Spark's
            // normal URL loader. Never retry a superseded request.
            packed = await loadPreviewPly(url, currentModelSize, controller.signal, handleProgress).catch(() => null);
            if (!isCurrentLoad()) {
              packed?.dispose();
              throw new DOMException('Cancelled', 'AbortError');
            }
          }
          const mesh = new SplatMesh({
            ...(packed ? { packedSplats: packed, splatEncoding: packed.splatEncoding } : { url, fileType }),
            ...(lodEnabled ? { lod: true, nonLod: true } : {}),
            enableLod: lodEnabled && state.lodCompareMode === 'lod',
            lodScale: effectivePreset.lodSplatScale,
            behindFoveate: effectivePreset.behindFoveate,
            coneFov0: effectivePreset.coneFov0,
            coneFov: effectivePreset.coneFov,
            coneFoveate: effectivePreset.coneFoveate,
            ...(paged !== undefined ? { paged } : {}),
            onProgress: handleProgress,
          });
          try {
            await mesh.initialized;
            if (packed) mesh.numSplats = packed.numSplats;
            if (tag) decodedCache.track(mesh, cacheKey, tag);
            return mesh;
          } catch (error) {
            // Failed RAD/streaming initialization may keep internal fetchers alive if not disposed.
            mesh.dispose();
            throw error;
          }
        };

        const looksLikeRad =
          currentModelFormat === 'rad' || /\.rad(?:\?|$)/i.test(currentModelUrl);
        const radCandidateUrl = state.radModeEnabled
          ? (looksLikeRad ? currentModelUrl : deriveRadUrl(currentModelUrl))
          : null;
        const shouldTryRad = Boolean(
          state.radModeEnabled &&
          radCandidateUrl &&
          !missingRadCache.has(radCandidateUrl),
        );

        let loadedWithRad = false;
        let splatMesh: SplatMesh | null = null;

        if (shouldTryRad && radCandidateUrl) {
          try {
            splatMesh = await createSplatMesh({
              url: radCandidateUrl,
              fileType: SplatFileType.RAD,
              paged: state.radPagedEnabled,
            });
            if (!isCurrentLoad()) {
              splatMesh.dispose();
              return;
            }
            loadedWithRad = true;
          } catch (error) {
            if (!isCurrentLoad()) {
              return;
            }
            if (!looksLikeRad && isNotFoundError(error)) {
              missingRadCache.add(radCandidateUrl);
            }
            console.warn('[Viewer] RAD load failed, fallback to default format:', error);
            if (looksLikeRad) throw error;
          }
        }

        if (!splatMesh) {
          splatMesh = await createSplatMesh({
            url: currentModelUrl,
            fileType: fallbackFileType,
          });
        }

        if (!isCurrentLoad()) {
          splatMesh.dispose();
          return;
        }

        ctx.scene.add(splatMesh);
        ctx.splatMesh = splatMesh;
        applyRevealEffectToMesh(revealEffectRuntimeRef.current, splatMesh);
        applyCurrentTransformSettings();

        if (!isCurrentLoad()) {
          ctx.scene.remove(splatMesh);
          splatMesh.dispose();
          if (ctx.splatMesh === splatMesh) {
            ctx.splatMesh = null;
            ctx.debugBounds = null;
          }
          return;
        }

        const hasComparison = lodEnabled && hasLodComparisonData(splatMesh);
        setCanCompareLod(hasComparison);
        setUsedRadLastLoad(loadedWithRad);
        applyCurrentLodSettings();

        setLoadingProgress(100);
        activeModelLoadingGenerationRef.current = null;
        setLoading(false);

        // Never interpolate from the previous model's coordinates on first paint.
        resetCamera(false);
      } catch (error) {
        if (isCurrentLoad()) {
          console.error('[Viewer] Error loading model:', error);
          setCanCompareLod(false);
          setUsedRadLastLoad(false);
          activeModelLoadingGenerationRef.current = null;
          setLoading(false);
        }
      }
    };

    load();
    return () => {
      cancelled = true;
      controller.abort();
      if (modelLoadGenerationRef.current === loadGeneration) {
        modelLoadGenerationRef.current += 1;
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    currentModelLoadKey,
    currentModelReloadToken,
    decodedCache,
    isViewerReady,
    applyCurrentLodSettings,
    applyCurrentTransformSettings,
    refreshDebugBounds,
    setCanCompareLod,
    setLoading,
    resetLoadingProgress,
    setLoadingProgress,
    setUsedRadLastLoad,
    resetCamera,
  ]); // Added isViewerReady to dependencies to ensure model loads after viewer re-init

  // ── Apply Angle / Distance Limits ───────────────────────────────────
  const applyLimits = useCallback(() => {
    const ctx = viewerRef.current;
    if (!ctx) return;

    const c = ctx.controls;
    applyControlLimits(c, isLimitsOn, ctx.openingOffset);
    c.update();
  }, [isLimitsOn]);

  useEffect(() => {
    applyLimits();
  }, [isLimitsOn, applyLimits]);

  return {
    viewerRef,
    isViewerReady,
    speedMode,
    resetCamera,
    toggleGyro,
    isGyroSupported,
    indicatorBallRef,
    joystick,
    xr,
    debugInfo,
    lens,
    adjustLens,
  };
};
