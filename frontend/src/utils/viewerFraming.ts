import type { SplatMesh } from '@sparkjsdev/spark';
import * as THREE from 'three';

import type { ViewerOrientationMode } from '@/types/modelPreview';

type Point = THREE.Vector3;
type Sample = { center: Point; opacity: number };
type Shape = {
  photo: { width: number; height: number; depth: number } | null;
  subject: { center: Point; radius: number } | null;
};

const shapes = new WeakMap<SplatMesh, Shape>();
const boxes = new WeakMap<SplatMesh, THREE.Box3>();
const MAX_SAMPLES = 8192;

function quantile(values: number[], fraction: number): number {
  values.sort((a, b) => a - b);
  return values[Math.floor((values.length - 1) * fraction)];
}

// Spark 2.0 stores xy in word 1 and z in the low half of word 2.
// Only read the centers. Decoding every SH, rotation and scale on each
// transform or camera reset used to block the main thread several times.
let halfValues: Float32Array | undefined;

export function getLocalBounds(mesh: SplatMesh): THREE.Box3 | null {
  if (!mesh.packedSplats && !mesh.extSplats) return null;
  const cached = boxes.get(mesh);
  if (cached) return cached.clone();
  const packed = mesh.packedSplats;
  const words = packed?.packedArray;
  let bounds: THREE.Box3;
  if (packed && words && packed.numSplats > 0 && words.length >= packed.numSplats * 4) {
    const half = halfValues ??= Float32Array.from({ length: 65536 }, (_, i) =>
      THREE.DataUtils.fromHalfFloat(i));
    bounds = new THREE.Box3();
    const point = new THREE.Vector3();
    for (let i = 0; i < packed.numSplats * 4; i += 4) {
      const xy = words[i + 1];
      point.set(half[xy & 65535], half[xy >>> 16], half[words[i + 2] & 65535]);
      if (Number.isFinite(point.x + point.y + point.z)) bounds.expandByPoint(point);
    }
  } else {
    bounds = mesh.getBoundingBox(true).clone();
  }
  if (bounds.isEmpty() || !bounds.min.toArray().concat(bounds.max.toArray()).every(Number.isFinite)) return null;
  boxes.set(mesh, bounds);
  return bounds.clone();
}

// This is a framing estimate only. File structure / provenance decide the
// coordinate convention before any geometry is sampled.
export function measureShape(count: number, read: (index: number) => Sample): Shape {
  const points: Point[] = [];
  const samples = Math.min(MAX_SAMPLES, count);
  for (let i = 0; i < samples; i++) {
    // Jitter each stratum deterministically to avoid repeating the same
    // column when a dense image grid is an exact multiple of the stride.
    const index = Math.floor((i + (i * 0.61803398875 % 1)) * count / samples);
    const { center, opacity } = read(index);
    if (opacity > 0.1 && Number.isFinite(center.x + center.y + center.z)) points.push(center.clone());
  }
  const result: Shape = { photo: null, subject: null };
  if (points.length < 64) return result;
  const front = points.filter(p => p.z > 1e-5);
  if (front.length > points.length * 0.95) {
    // Reproject from the original optical center. Ratios are invariant to
    // depth and recover the image cone even after SPZ stripped the intrinsics.
    const width = quantile(front.map(p => Math.abs(p.x / p.z)), 0.98);
    const height = quantile(front.map(p => Math.abs(p.y / p.z)), 0.98);
    const central = front.filter(p => Math.abs(p.x / p.z) < width * 0.45 && Math.abs(p.y / p.z) < height * 0.45);
    if (central.length >= 16 && width > 0.005 && height > 0.005 && Math.max(width, height) < 8) {
      const depth = Math.min(quantile(central.map(p => p.z), 0.25), quantile(front.map(p => p.z), 0.15) * 1.5);
      result.photo = { width, height, depth };
    }
  }

  // A few distant, almost invisible centers can move an AABB by hundreds
  // of scene units. Refine a component-wise median on the densest core.
  let core = points;
  for (let step = 0; step < 4; ++step) {
    const center = new THREE.Vector3(
      quantile(core.map(p => p.x), 0.5),
      quantile(core.map(p => p.y), 0.5),
      quantile(core.map(p => p.z), 0.5),
    );
    const radius = quantile(points.map(p => p.distanceTo(center)), 0.30);
    if (radius < 1e-6 || !Number.isFinite(radius)) break;
    result.subject = { center, radius };
    core = points.filter(p => p.distanceToSquared(center) <= radius * radius);
  }
  return result;
}

export function estimateOpeningView(
  mesh: SplatMesh, aspect: number, orientation: ViewerOrientationMode, isSingleImage: boolean,
) {
  const source = mesh.packedSplats ?? mesh.extSplats;
  if (!source || !source.numSplats || !(aspect > 0)) return null;
  let shape = shapes.get(mesh);
  if (!shape) {
    shape = measureShape(source.numSplats, i => source.getSplat(i));
    shapes.set(mesh, shape);
  }
  const { photo, subject } = shape;
  const up = new THREE.Vector3(0, 1, 0);
  if (orientation === 'default' && isSingleImage && photo) {
    const fov = THREE.MathUtils.radToDeg(2 * Math.atan(Math.max(photo.height, photo.width / aspect)));
    const depth = photo.depth * mesh.matrixWorld.getMaxScaleOnAxis();
    return { position: new THREE.Vector3(), target: new THREE.Vector3(0, 0, -depth), up,
      fov: THREE.MathUtils.clamp(fov, 1.1, 165), mode: 'image-camera' as const };
  }
  if (orientation !== 'y-front' || !subject) return null;
  const target = subject.center.clone().applyMatrix4(mesh.matrixWorld);
  const radius = subject.radius * mesh.matrixWorld.getMaxScaleOnAxis();
  const fov = 50;
  const distance = radius * 1.14 / (Math.tan(THREE.MathUtils.degToRad(fov / 2)) * Math.min(aspect, 1));
  const position = target.clone().addScaledVector(new THREE.Vector3(0, 0.2, 1).normalize(), distance);
  return { position, target, up, fov, mode: 'subject-centered' as const };
}

export function lensFieldOfView(original: number, focalScale: number) {
  const tangent = Math.tan(THREE.MathUtils.degToRad(original) / 2);
  return THREE.MathUtils.clamp(THREE.MathUtils.radToDeg(2 * Math.atan(tangent / focalScale)), 1, 175);
}
