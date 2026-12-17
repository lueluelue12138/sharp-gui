import * as THREE from 'three';

import type {
  CameraConfig,
  CurrentModelDescriptor,
  ViewerCameraHint,
  ViewerOrientationMode,
} from '@/types';

interface ViewerRotation {
  rotationX: number;
  rotationY: number;
  rotationZ: number;
}

interface ViewerLoadGuardInput<TContext> {
  cancelled: boolean;
  generation: number;
  activeGeneration: number;
  context: TContext;
  activeContext: TContext | null;
}

const yFrontOrientationQuaternion = new THREE.Quaternion()
  .setFromAxisAngle(new THREE.Vector3(1, 0, 0), Math.PI / 2);

const CAMERA_RESET_CENTER_LATERAL_RATIO = 0.25;
const CAMERA_RESET_CENTER_MIN_OFFSET = 0.2;
const CAMERA_RESET_FIT_PADDING = 1.15;

export function getBoundsCameraView(
  bounds: THREE.Box3,
  camera: Pick<THREE.PerspectiveCamera, 'fov' | 'aspect'>,
  model: Pick<CurrentModelDescriptor, 'source' | 'sourceMediaType'> | null,
  orientation: ViewerOrientationMode,
  config: Pick<CameraConfig, 'initialPosition' | 'minDistance' | 'maxDistance'>,
) {
  const position = new THREE.Vector3(...config.initialPosition);
  const center = bounds.getCenter(new THREE.Vector3());
  const size = bounds.getSize(new THREE.Vector3());
  const lateralOffset = Math.hypot(center.x - position.x, center.y - position.y);
  const maxAxis = Math.max(size.x, size.y, size.z, 0.001);
  const shouldCenter = orientation === 'y-front' || lateralOffset > Math.max(
    CAMERA_RESET_CENTER_MIN_OFFSET,
    maxAxis * CAMERA_RESET_CENTER_LATERAL_RATIO,
  );
  const isGeneratedImage = orientation === 'default' && model?.sourceMediaType === 'image'
    && (model.source === 'gallery' || model.source === 'model-asset-generated');
  const frontZ = bounds.max.z;
  // At the default orbit limit, the bounds-centered camera would be inside the scene.
  const wouldCenterInsideScene = position.z >= frontZ && center.z + config.maxDistance < frontZ;

  if (shouldCenter && !(isGeneratedImage && wouldCenterInsideScene)) {
    const halfFovTangent = Math.tan(THREE.MathUtils.degToRad(camera.fov) / 2);
    const aspect = Math.max(camera.aspect || 1, 0.001);
    const fitHeightDistance = size.y / (2 * halfFovTangent);
    const fitWidthDistance = size.x / (2 * halfFovTangent * aspect);
    const fitDepthDistance = size.z + config.minDistance;
    const distance = Math.max(
      config.minDistance,
      fitHeightDistance,
      fitWidthDistance,
      fitDepthDistance,
    ) * CAMERA_RESET_FIT_PADDING;
    return {
      position: center.clone().add(new THREE.Vector3(0, 0, distance)),
      target: center,
      mode: 'bounds-centered' as const,
    };
  }

  const distToFront = Math.max(0.1, position.z - frontZ);
  const offset = distToFront + 0.08 * Math.pow(distToFront, 2);
  // Clamp the pivot distance up front so OrbitControls preserves the starting camera.
  const pivotDistance = shouldCenter
    ? THREE.MathUtils.clamp(offset, config.minDistance, config.maxDistance)
    : offset;
  return {
    position,
    target: position.clone().add(new THREE.Vector3(0, 0, -pivotDistance)),
    mode: 'bounds-default' as const,
  };
}

export function getReconstructionCameraView(
  hint: ViewerCameraHint | null | undefined,
  modelMatrixWorld: THREE.Matrix4,
  viewportAspect: number,
) {
  if (!hint || !Number.isFinite(viewportAspect) || viewportAspect <= 0) return null;
  const vectors = [hint.position, hint.target, hint.up];
  if (!vectors.every((vector) => Array.isArray(vector) && vector.length === 3
    && vector.every((value) => typeof value === 'number' && Number.isFinite(value) && Math.abs(value) <= 1e6))) return null;
  if (!Number.isFinite(hint.fov_y_degrees) || hint.fov_y_degrees <= 1 || hint.fov_y_degrees >= 179
    || !Number.isFinite(hint.aspect) || hint.aspect <= 0.01 || hint.aspect >= 100) return null;

  const position = new THREE.Vector3(...hint.position).applyMatrix4(modelMatrixWorld);
  const target = new THREE.Vector3(...hint.target).applyMatrix4(modelMatrixWorld);
  const up = new THREE.Vector3(...hint.up).transformDirection(modelMatrixWorld);
  const forward = target.clone().sub(position);
  if (!position.toArray().concat(target.toArray(), up.toArray()).every(Number.isFinite)
    || forward.clone().cross(up).lengthSq() < 1e-12) return null;

  // Preserve the source camera's horizontal coverage in narrower viewer panels.
  const tangent = Math.tan(THREE.MathUtils.degToRad(hint.fov_y_degrees) / 2);
  const fov = THREE.MathUtils.clamp(THREE.MathUtils.radToDeg(
    2 * Math.atan(tangent * Math.max(1, hint.aspect / viewportAspect)),
  ), 1.01, 175);
  return { position, target, up, fov };
}

export function composeViewerModelQuaternion(
  rotation: ViewerRotation,
  orientationMode: ViewerOrientationMode,
): THREE.Quaternion {
  const userQuaternion = new THREE.Quaternion().setFromEuler(
    new THREE.Euler(rotation.rotationX, rotation.rotationY, rotation.rotationZ),
  );

  if (orientationMode === 'y-front') {
    userQuaternion.premultiply(yFrontOrientationQuaternion);
  }

  return userQuaternion;
}

export function isViewerLoadCurrent<TContext>({
  cancelled,
  generation,
  activeGeneration,
  context,
  activeContext,
}: ViewerLoadGuardInput<TContext>): boolean {
  return (
    !cancelled
    && generation === activeGeneration
    && context === activeContext
  );
}

export function getViewerModelLoadKey(
  descriptor: CurrentModelDescriptor | null,
): string | null {
  if (!descriptor) return null;

  return JSON.stringify([
    descriptor.id,
    descriptor.url,
    descriptor.format,
    descriptor.size,
    descriptor.source,
    descriptor.sourceMediaType,
    descriptor.viewerOrientation,
    descriptor.viewerCamera,
    descriptor.viewerTransform,
  ]);
}
