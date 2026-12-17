import type { SparkRenderer, SplatMesh } from '@sparkjsdev/spark';
import * as THREE from 'three';

// Prefer a separate background pass when overdraw is concentrated at
// distance. Otherwise scale the radius cap with sigma during slow motion.
export function createPreviewSchedule(
  spark: SparkRenderer,
  selectBackground?: (mesh: SplatMesh | null, camera: THREE.PerspectiveCamera, canMeasure: boolean, prepareOnly: boolean) => boolean,
) {
  const fullSigma = spark.maxStdDev;
  const fullRadius = spark.maxPixelRadius;
  const position = new THREE.Vector3();
  const rotation = new THREE.Quaternion();
  const projection = new THREE.Matrix4();
  let mesh: SplatMesh | null = null;
  let version = -1;
  let lastChange = 0;
  let movingUntil = 0;
  let motionStart = 0;
  let intervals = 0;
  let busy = false;
  let layered = false;
  let prepared = false;
  let lastWidth = 0;
  let lastHeight = 0;

  return (
    now: number, camera: THREE.PerspectiveCamera, model: SplatMesh | null,
    preset: string, continuous: boolean, width: number, height: number,
  ) => {
    const swapped = mesh !== model;
    const moved = position.distanceToSquared(camera.position) > 1e-14
      || 1 - Math.abs(rotation.dot(camera.quaternion)) > 1e-12
      || !projection.equals(camera.projectionMatrix);
    const resized = lastWidth !== width || lastHeight !== height;
    // Spark ignores very small camera deltas. Re-sort once at the actual
    // end pose so the final image doesn't depend on the last orbit step.
    if (movingUntil && now >= movingUntil && !moved && !swapped && !continuous) {
      model?.updateVersion();
      prepared = false;
    }
    if (continuous || swapped || resized || now >= movingUntil) {
      motionStart = now;
      intervals = 0;
      busy = false;
      movingUntil = 0;
    }
    if (moved && !continuous && !swapped && !resized) {
      // Sample full-quality frames first. Keep fast scenes at full quality
      // and latch the optimization for a slow gesture to avoid oscillation.
      if (movingUntil && ++intervals >= 4) {
        if (now - motionStart > intervals * 17) busy = true;
        intervals = 0;
        motionStart = now;
      }
      movingUntil = now + 90;
    }

    const large = model && model.numSplats >= 750_000;
    const interactive = movingUntil > now && large;
    const allowLayers = large && !continuous && (preset === 'performance' || preset === 'balanced');
    if (!allowLayers || swapped || resized) prepared = false;
    // Prepare the initial pose as soon as the complete sorted set exists.
    // Waiting for idle misses drags that start on the very first paint.
    const prepare = !!allowLayers && !prepared && spark.activeSplats === model.numSplats;
    const useLayers = selectBackground?.(allowLayers && (interactive || prepare) ? model : null, camera,
      prepare || busy || preset === 'performance', !interactive) ?? false;
    if (prepare) prepared = true;
    const sigma = useLayers ? fullSigma : interactive && busy && preset === 'balanced' ? 2.42
      : interactive && preset === 'performance' ? 2.27 : fullSigma;
    if (continuous || swapped || moved || version !== (model?.version ?? -1) || resized || layered !== useLayers
      || spark.sortDirty || spark.sorting || spark.dirty || sigma !== spark.maxStdDev) {
      lastChange = now;
    }
    spark.maxStdDev = sigma;
    layered = useLayers;
    spark.maxPixelRadius = fullRadius * (sigma / fullSigma);
    if (moved) {
      position.copy(camera.position);
      rotation.copy(camera.quaternion);
      projection.copy(camera.projectionMatrix);
    }
    version = model?.version ?? -1;
    mesh = model;
    lastWidth = width;
    lastHeight = height;
    // Give asynchronous accumulation and sorting time to publish their
    // final frame. A dirty event wakes the viewer even after this interval.
    return now - lastChange < 250;
  };
}
