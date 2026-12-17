import type { SparkRenderer, SplatMesh } from '@sparkjsdev/spark';
import * as THREE from 'three';

// Keep the native framebuffer, all centers, SH and depth sorting. Limit only
// the faint outer tails while orbiting. The radius cap scales with sigma to
// avoid enlarging the footprint of oversized, near-camera splats.
export function createPreviewSchedule(spark: SparkRenderer) {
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
      if (movingUntil && ++intervals >= 4 && now - motionStart > intervals * 17) busy = true;
      movingUntil = now + 90;
    }

    const interactive = movingUntil > now && model && model.numSplats >= 750_000;
    const sigma = interactive && busy && preset === 'balanced' ? 2.42
      : interactive && preset === 'performance' ? 2.27 : fullSigma;
    if (continuous || swapped || moved || version !== (model?.version ?? -1) || resized
      || spark.sortDirty || spark.sorting || spark.dirty || sigma !== spark.maxStdDev) {
      lastChange = now;
    }
    spark.maxStdDev = sigma;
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
