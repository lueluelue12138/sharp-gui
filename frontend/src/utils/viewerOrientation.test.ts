import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { PackedSplats } from '@sparkjsdev/spark';
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

import { DEFAULT_CAMERA_CONFIG } from './camera.js';
import { canEditModelAsset, resolveModelAssetSource } from './modelAssets.js';
import { getShareBoundsView } from './shareFraming.js';
import { getNextModelReloadToken } from './modelPreviewState.js';
import { resolveViewerOrientation } from './viewerOrientation.js';
import { detectImportedModelOrientation, hasMlSharpPlyHeader } from './importedModelPreview.js';
import { estimateOpeningView, getLocalBounds, lensFieldOfView, measureShape } from './viewerFraming.js';
import { createPreviewSchedule } from './viewerRender.js';
import { createBackgroundPass } from './viewerBackground.js';
import { createViewerCache } from './viewerCache.js';
import { decodePreviewPly, parsePreviewPly } from './viewerPly.js';
import type { SparkRenderer, SplatMesh } from '@sparkjsdev/spark';
import {
  composeViewerModelQuaternion,
  getBoundsCameraView,
  getReconstructionCameraView,
  getViewerModelLoadKey,
  isViewerLoadCurrent,
} from './viewerRuntime.js';

import type {
  CurrentModelDescriptor,
  ViewerCameraHint,
  ViewerOrientationInput,
} from '../types/modelPreview.js';
import type { ModelAsset } from '../types/modelAsset.js';

const cameraHint: ViewerCameraHint = {
  position: [1, 2, 3], target: [1, 2, 6], up: [0, 1, 0],
  fov_y_degrees: 50, aspect: 16 / 9,
};

describe('large PLY preview', () => {
  const names = ['x', 'y', 'z', 'opacity', 'rot_0', 'rot_1', 'rot_2', 'rot_3',
    'scale_0', 'scale_1', 'scale_2', 'f_dc_0', 'f_dc_1', 'f_dc_2',
    ...Array.from({ length: 45 }, (_, i) => 'f_rest_' + i)];
  const stride = names.length * 4;
  const encode = (s: string) => new TextEncoder().encode(s);
  const header = (count: number) => ['ply', 'format binary_little_endian 1.0', 'comment vertex payload',
    'element vertex ' + count, ...names.map(name => 'property float ' + name), 'end_header', ''].join('\r\n');

  it('requires an exact uncompressed fixed stride and declines unexpected metadata and index tables', () => {
    const h = header(2000000);
    const size = h.length + 2000000 * stride;
    assert.equal(parsePreviewPly(encode(h), size)?.count, 2000000);
    assert.equal(parsePreviewPly(encode(h), size - 1), null);
    for (const other of [h.replace('binary_little_endian', 'ascii'), h.replace('float x', 'float y'),
      h.replace('end_header', 'element face 0\r\nend_header'), h.replace('float y', 'uchar y'),
      h.replace('float x', 'float u'), h.slice(0, -3)]) {
      assert.equal(parsePreviewPly(encode(other), other.length + 2000000 * stride), null);
    }
  });

  it('preserves all attributes across split headers, partial records and out-of-order worker replies', async () => {
    const count = 131072 + 37;
    const h = encode(header(count));
    const data = new Uint8Array(h.length + count * stride);
    data.set(h);
    data[h.length] = 5;
    data[h.length + 131072 * stride] = 8;
    const stream = new ReadableStream<Uint8Array>({ start(c) {
      c.enqueue(data.subarray(0, 13));
      c.enqueue(data.subarray(13, 100003));
      c.enqueue(data.subarray(100003));
      c.close();
    } });
    const progress: number[] = [];
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    const result = await decodePreviewPly(stream, data.length, new AbortController().signal,
      event => progress.push(event.loaded), async bytes => {
        const layout = parsePreviewPly(bytes.subarray(0, 8192), bytes.length)!;
        const marker = bytes[layout.length];
        const part = new PackedSplats();
        part.numSplats = layout.count;
        for (let level = 0; level < 4; level++) part.ensureSplatsSh(level, layout.count).fill(marker + level);
        if (layout.count === 131072) await gate;
        else setTimeout(release, 0);
        return part;
      });
    assert.equal(result?.numSplats, count);
    assert.deepEqual(progress, [h.length + 37 * stride, data.length]);
    for (let level = 0; level < 4; level++) {
      const words = level === 1 ? 2 : 4;
      const values: Uint32Array = result!.ensureSplatsSh(level, count);
      assert.equal(values[131072 * words - 1], 5 + level);
      assert.equal(values[131072 * words], 8 + level);
      assert.equal(values[count * words - 1], 8 + level);
    }
    result?.dispose();
  });

  it('drops replies after cancellation or decode failure without publishing a partial model', async () => {
    for (const abort of [true, false]) {
      const ctrl = new AbortController();
      const h = encode(header(100));
      const bytes = new Uint8Array(h.length + 100 * stride);
      bytes.set(h);
      let updates = 0;
      const stream = new ReadableStream<Uint8Array>({ start(c) { c.enqueue(bytes); c.close(); } });
      const result = await decodePreviewPly(stream, bytes.length, ctrl.signal, () => { updates++; }, async () => {
        if (!abort) throw new Error('decoder failed');
        ctrl.abort();
        return new PackedSplats();
      });
      assert.equal(result, null);
      assert.equal(updates, 0);
    }
  });
});

describe('large scene motion rendering', () => {
  const vertex = `void main() {
    ivec2 orderingCoord = ivec2((gl_InstanceID >> 2) & 4095, gl_InstanceID >> 14);
    uint splatIndex = texelFetch(ordering, orderingCoord, 0)[gl_InstanceID & 3];
  }`;

  function setup(vertexShader = vertex) {
    const camera = new THREE.PerspectiveCamera(50, 16 / 9, 0.02, 2400);
    const scene = new THREE.Scene();
    const geometry = new THREE.InstancedBufferGeometry();
    const viewport = new THREE.Vector4(0, 0, 1280, 720);
    const draws: number[][] = [];
    const count = 1956937;
    const renderer = {
      autoClear: true, xr: { isPresenting: false }, domElement: { width: 1920, height: 1080 },
      getRenderTarget: () => null, getPixelRatio: () => 1.5,
      compile() {}, initTexture() {}, copyFramebufferToTexture() {},
      getViewport: (v: THREE.Vector4) => v.copy(viewport),
      setViewport(x: number | THREE.Vector4, y: number, w: number, h: number) {
        if (typeof x === 'number') viewport.set(x, y, w, h);
        else viewport.copy(x);
      },
      render(object: THREE.Object3D) {
        if (object !== scene) return;
        spark.onBeforeRender(spark.renderer, scene, camera);
        draws.push([spark.material.uniforms.firstSplat?.value ?? 0, geometry.instanceCount, viewport.z]);
      },
    };
    const before = () => { geometry.instanceCount = count; };
    const spark = { geometry, renderer, material: new THREE.ShaderMaterial({ vertexShader }),
      activeSplats: count, autoUpdate: true, premultipliedAlpha: true, sortRadial: true, onBeforeRender: before,
      maxStdDev: Math.sqrt(8), maxPixelRadius: 512 } as unknown as SparkRenderer;
    const mesh = { id: 1, matrixWorld: new THREE.Matrix4(), numSplats: count, packedSplats: {
      numSplats: count,
      getSplat: (i: number) => ({
        center: new THREE.Vector3(0, 0, i < count / 32 ? -8 : -2),
        scales: new THREE.Vector3().setScalar(i < count / 32 ? 0.4 : 0.001), opacity: 1,
      }),
    } } as unknown as SplatMesh;
    return { spark, mesh, camera, scene, viewport, draws, renderer, before, pass: createBackgroundPass(spark) };
  }

  it('draws an exact partition at fractional DPR, restores a full idle frame and invalidates stale estimates', () => {
    const { spark, mesh, camera, scene, draws, pass } = setup();
    assert.equal(pass.select(mesh, camera, false), false);
    assert.equal(pass.select(mesh, camera, true), true);
    pass.render(scene, camera);
    assert.equal(pass.select(null, camera, false), false);
    pass.render(scene, camera);
    const cut = Math.floor(mesh.numSplats / 32);
    assert.deepEqual(draws, [[0, cut, 320], [cut, mesh.numSplats - cut, 1280], [0, mesh.numSplats, 1280]]);
    assert.equal(spark.material.vertexShader.match(/gl_InstanceID \+ firstSplat/g)?.length, 3);
    assert.equal(pass.select(mesh, camera, false), true);
    camera.position.x = 2;
    assert.equal(pass.select(mesh, camera, false), false);
    camera.position.x = 0;
    camera.rotateY(Math.PI);
    assert.equal(pass.select(mesh, camera, true), false);
    pass.dispose();
  });

  it('restores GPU state on failure and avoids unsupported shaders, partial loads and fine backgrounds', () => {
    const { spark, mesh, camera, scene, viewport, renderer, before, pass } = setup();
    spark.activeSplats--;
    assert.equal(pass.select(mesh, camera, true), false);
    spark.activeSplats++;
    assert.equal(pass.select(mesh, camera, true), true);
    renderer.copyFramebufferToTexture = () => { throw new Error('copy failed'); };
    assert.throws(() => pass.render(scene, camera), /copy failed/);
    assert.equal(spark.onBeforeRender, before);
    assert.equal(spark.autoUpdate && renderer.autoClear, true);
    assert.equal(spark.material.uniforms.firstSplat.value, 0);
    assert.equal(viewport.z, 1280);
    const fine = setup();
    const packed = fine.mesh.packedSplats!;
    const sample = packed.getSplat.bind(packed);
    packed.getSplat = i => i < fine.mesh.numSplats / 32
      ? { ...sample(i), scales: new THREE.Vector3(2, 0.023, 0.001) }
      : { ...sample(i), opacity: 0 };
    assert.equal(fine.pass.select(fine.mesh, camera, true), false);
    const other = setup('void main() {}');
    assert.equal(other.pass.select(mesh, camera, true), false);
    assert.equal(other.spark.material.vertexShader, 'void main() {}');
    pass.dispose();
    fine.pass.dispose();
    other.pass.dispose();
  });

  it('prepares on a full first paint, layers the first drag and clears it for noninteractive views', () => {
    const { spark, mesh, camera, scene, draws, pass } = setup();
    const schedule = createPreviewSchedule(spark, pass.select);
    const frame = (t: number, mode = 'balanced', continuous = false) => {
      camera.position.x += 0.001;
      schedule(t, camera, mesh, mode, continuous, 1920, 1080);
      draws.length = 0;
      pass.render(scene, camera);
      return draws.length;
    };
    assert.equal(frame(0), 1);
    assert.equal(frame(8), 2);
    assert.equal(frame(100), 2);
    assert.equal(spark.maxStdDev, Math.sqrt(8));
    assert.equal(frame(110, 'detail'), 1);
    assert.equal(frame(120, 'performance', true), 1);
    assert.equal(frame(130, 'performance'), 2);
    assert.equal(frame(140, 'manual'), 1);
    pass.dispose();
  });
});

describe('preview framing and motion', () => {
  function imageSample(i: number) {
    const depth = i % 3 === 0 ? 2 : 250;
    return {
      center: new THREE.Vector3(depth * ((i % 100) - 49.5) / 500,
        depth * (Math.floor(i / 100) - 49.5) / 333, depth),
      opacity: 1,
    };
  }

  it('recovers a narrow photo cone despite a distant background, independent of geometry scale', () => {
    const mesh = { packedSplats: { numSplats: 10000, getSplat: imageSample },
      matrixWorld: new THREE.Matrix4().makeScale(2, -2, -2) } as unknown as SplatMesh;
    const view = estimateOpeningView(mesh, 16 / 9, 'default', true)!;
    assert.equal(view.mode, 'image-camera');
    assert.ok(view.fov > 16 && view.fov < 18);
    assert.ok(view.position.length() < 1e-7);
    assert.ok(view.target.z >= -6 && view.target.z <= -4);
    assert.ok(estimateOpeningView(mesh, 0.4, 'default', true)!.fov > view.fov);
    assert.equal(estimateOpeningView(mesh, 1, 'default', false), null);
    assert.equal(estimateOpeningView(mesh, 1, 'y-front', false)?.mode, 'subject-centered');
    assert.equal(resolveViewerOrientation({ sourceMediaType: 'multiview' }).mode, 'y-front');
    assert.equal(measureShape(10, imageSample).photo, null);
  });

  it('keeps a compact subject in front of the camera despite extreme and invisible outliers', () => {
    const shape = measureShape(4096, i => ({
      center: i % 7 ? new THREE.Vector3(1 + Math.sin(i), 2 + Math.cos(i), i % 3)
        : new THREE.Vector3(1e5, 3e4, -8e4),
      opacity: i % 13 ? 1 : 0,
    }));
    assert.ok(shape.subject && shape.subject.center.length() < 6 && shape.subject.radius < 2);
    assert.equal(shape.photo, null);
  });

  it('keeps focus-plane size under perspective changes and allows independent focal adjustment', () => {
    const halfHeight = (fov: number, distance: number) => distance * Math.tan(fov * Math.PI / 360);
    const initial = halfHeight(50, 3);
    assert.ok(Math.abs(halfHeight(lensFieldOfView(50, 1.5), 4.5) - initial) < 1e-9);
    assert.ok(Math.abs(halfHeight(lensFieldOfView(50, 2), 3) - initial / 2) < 1e-9);
  });

  it('decodes packed bounds once, skips invalid positions, and isolates transformed copies', () => {
    const half = THREE.DataUtils.toHalfFloat;
    const words = new Uint32Array([0, half(-3) | (half(7) << 16), half(-2), 0,
      0, half(8) | (half(2) << 16), half(6) | (81 << 16), 0, 0, 0x7c00, 0, 0]);
    const mesh = { packedSplats: { packedArray: words, numSplats: 3 } } as unknown as SplatMesh;
    const bounds = getLocalBounds(mesh)!;
    assert.deepEqual(bounds.min.toArray(), [-3, 2, -2]);
    bounds.translate(new THREE.Vector3(1, 1, 1));
    assert.deepEqual(getLocalBounds(mesh)!.max.toArray(), [8, 7, 6]);
  });

  it('restores full tails on idle, detail, editing and model changes, then wakes on sort', () => {
    const spark = { maxStdDev: Math.sqrt(8), maxPixelRadius: 512 } as SparkRenderer;
    let settles = 0;
    const mesh = { version: 0, numSplats: 2e6, updateVersion() { settles++; } } as SplatMesh;
    const camera = new THREE.PerspectiveCamera();
    const schedule = createPreviewSchedule(spark);
    const draw = (time: number, mode = 'balanced', continuous = false) =>
      schedule(time, camera, mesh, mode, continuous, 1920, 1080);
    assert.equal(draw(0), true);
    camera.position.x = 1;
    assert.equal(draw(10), true);
    assert.equal(spark.maxStdDev, Math.sqrt(8));
    for (let t = 30; t <= 90; t += 20) { camera.position.x++; draw(t); }
    assert.ok(spark.maxStdDev < Math.sqrt(8));
    assert.equal(draw(200), true);
    assert.equal(spark.maxPixelRadius, 512);
    assert.equal(draw(500), false);
    assert.equal(settles, 1);
    spark.dirty = true;
    assert.equal(draw(600), true);
    camera.position.x++;
    draw(620, 'detail');
    assert.equal(spark.maxStdDev, Math.sqrt(8));
    draw(630, 'balanced', true);
    assert.equal(spark.maxStdDev, Math.sqrt(8));
  });

  it('only reuses the preceding matching revision and omits GPU resources', () => {
    const cache = createViewerCache();
    const mesh = { dispose() {}, packedSplats: {
      numSplats: 1, packedArray: new Uint32Array(4), extra: { sh1: new Uint32Array(2), sh1Texture: {} },
    } } as unknown as SplatMesh;
    cache.track(mesh, 'scan:1', Promise.resolve('"etag"'));
    cache.release(mesh);
    assert.equal(cache.take('scan:2'), null);
    cache.release(mesh);
    assert.deepEqual(Object.keys(cache.take('scan:1')!.data.extra), ['sh1']);
    assert.equal(cache.take('scan:1'), null);
  });
});

describe('bounded external model detection', () => {
  const sharpHeader = [
    'ply', 'format binary_little_endian 1.0', 'element vertex 9',
    ...['x', 'y', 'z', 'f_dc_0', 'f_dc_1', 'f_dc_2', 'opacity', 'scale_0', 'scale_1',
      'scale_2', 'rot_0', 'rot_1', 'rot_2', 'rot_3'].map((name) => `property float ${name}`),
    'element extrinsic 16', 'property float extrinsic',
    'element intrinsic 9', 'property float intrinsic',
    'element image_size 2', 'property uint image_size',
    'element frame 2', 'property int frame',
    'element disparity 2', 'property float disparity',
    'element color_space 1', 'property uchar color_space',
    'element version 3', 'property uchar version', 'end_header', '',
  ].join('\n');

  it('recognizes complete ml-sharp PLY structure in temporary previews', async () => {
    assert.equal(hasMlSharpPlyHeader(sharpHeader), true);
    assert.equal(hasMlSharpPlyHeader(sharpHeader.replaceAll('\n', '\r\n')), true);
    assert.equal(await detectImportedModelOrientation(new Blob([sharpHeader]), 'ply'), 'default');
  });

  it('does not guess from incomplete schemas, filenames or compressed formats', async () => {
    for (const header of [sharpHeader.replace('element intrinsic 9', 'element camera 9'),
      sharpHeader.replace('element extrinsic 16', 'element extrinsic 12'),
      sharpHeader.replace('property uint image_size', 'property float image_size'),
      sharpHeader.replace('element vertex 9', 'element vertex NaN'),
      sharpHeader.replace('end_header', ''), 'ply\ncomment ml-sharp\nend_header\n']) {
      assert.equal(hasMlSharpPlyHeader(header), false);
      assert.equal(await detectImportedModelOrientation(new Blob([header]), 'ply'), 'y-front');
    }
    assert.equal(await detectImportedModelOrientation(new Blob([sharpHeader]), 'spz'), 'y-front');
  });
});

it('edit capability comes from the verified file structure, not format or media labels', () => {
  const asset: ModelAsset = {
    id: 'source', name: 'source', source_type: 'video', primary_format: 'ply',
    formats: ['ply', 'spz'], size: 100, available: true, tags: [],
  };
  assert.equal(canEditModelAsset(asset), false);
  assert.equal(canEditModelAsset({ ...asset, editor_supported: false }), false);
  assert.equal(canEditModelAsset({ ...asset, source_type: 'generated', source_media_type: 'image', editor_supported: true }), true);
  assert.equal(canEditModelAsset({ ...asset, editor_supported: true, available: false }), false);
});

describe('reconstruction camera framing', () => {
  it('transforms the source camera with the model, preserving input data', () => {
    const original = structuredClone(cameraHint);
    const matrix = new THREE.Matrix4().compose(
      new THREE.Vector3(4, 5, 6),
      new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(1, 0, 0), Math.PI / 2),
      new THREE.Vector3(2, 2, 2),
    );
    const view = getReconstructionCameraView(cameraHint, matrix, 16 / 9);
    assert.ok(view);
    assert.ok(view.position.distanceTo(new THREE.Vector3(6, -1, 10)) < 1e-9);
    assert.ok(view.target.distanceTo(new THREE.Vector3(6, -7, 10)) < 1e-9);
    assert.ok(view.up.distanceTo(new THREE.Vector3(0, 0, 1)) < 1e-9);
    assert.ok(Math.abs(view.fov - 50) < 1e-9);
    assert.deepEqual(cameraHint, original);
  });

  it('keeps horizontal coverage in a portrait panel and falls back for invalid hints', () => {
    const matrix = new THREE.Matrix4();
    const view = getReconstructionCameraView(cameraHint, matrix, 0.8);
    assert.ok(view && view.fov > 50);
    assert.equal(getReconstructionCameraView(null, matrix, 1), null);
    assert.equal(getReconstructionCameraView({ ...cameraHint, target: cameraHint.position }, matrix, 1), null);
    assert.equal(getReconstructionCameraView({ ...cameraHint, up: [0, 0, 1] }, matrix, 1), null);
    assert.equal(getReconstructionCameraView({ ...cameraHint, aspect: NaN }, matrix, 1), null);
    assert.equal(getReconstructionCameraView(cameraHint, matrix, 0), null);
  });
});

describe('bounds camera reset', () => {
  const config = DEFAULT_CAMERA_CONFIG;
  const model = { source: 'gallery', sourceMediaType: 'image' } as const;
  const camera = new THREE.PerspectiveCamera(config.fov, 2048 / 1016);
  const makeBounds = (center: [number, number, number], size: [number, number, number]) =>
    new THREE.Box3().setFromCenterAndSize(new THREE.Vector3(...center), new THREE.Vector3(...size));
  const deepBounds = makeBounds([2.47, 46.69, -94.48], [172.06, 152.75, 185.29]);

  for (const [name, bounds] of [
    ['seaside table', deepBounds],
    ['airplane', makeBounds([0.16, 48.2, -78.08], [115.92, 131.82, 153.24])],
    ['portrait', makeBounds([-37.74, 35.05, -89.12], [139.28, 73.24, 175.17])],
    ['front surface beyond the orbit limit', makeBounds([0, 40, -85], [100, 90, 140])],
  ] as const) {
    it(`keeps the generated image camera in front of the ${name} after OrbitControls updates`, () => {
      for (const source of ['gallery', 'model-asset-generated'] as const) {
        const view = getBoundsCameraView(bounds, camera, { ...model, source }, 'default', config);
        const controls = new OrbitControls(camera);
        controls.minDistance = config.minDistance;
        controls.maxDistance = config.maxDistance;
        camera.position.copy(view.position);
        controls.target.copy(view.target);
        controls.update();

        assert.equal(view.mode, 'bounds-default');
        assert.ok(camera.position.distanceTo(new THREE.Vector3(...config.initialPosition)) < 1e-9);
        assert.ok(camera.getWorldDirection(new THREE.Vector3()).distanceTo(new THREE.Vector3(0, 0, -1)) < 1e-9);
        assert.ok(controls.getDistance() <= config.maxDistance);
        assert.ok(camera.position.z > bounds.max.z);
      }
    });
  }

  it('preserves normal image framing and bounds centering that stays outside the model', () => {
    const indoorBounds = makeBounds([-1.56, 0.93, -5.15], [12.16, 9.32, 8.59]);
    const indoor = getBoundsCameraView(indoorBounds, camera, model, 'default', config);
    assert.equal(indoor.mode, 'bounds-default');
    assert.deepEqual(indoor.position.toArray(), config.initialPosition);
    assert.ok(indoor.target.distanceTo(new THREE.Vector3(0, 0, -1.130282)) < 1e-9);

    const shallowBounds = makeBounds([9, 0, -8], [10, 5, 8]);
    const shallow = getBoundsCameraView(shallowBounds, camera, model, 'default', config);
    assert.equal(shallow.mode, 'bounds-centered');
    assert.deepEqual(shallow.target.toArray(), [9, 0, -8]);
  });

  it('preserves bounds centering for video, imported, temporary, and unknown models', () => {
    const sources = [
      { ...model, sourceMediaType: 'video' },
      { ...model, sourceMediaType: null },
      { ...model, source: 'model-asset-imported' },
      { ...model, source: 'temporary' },
    ] as const;
    for (const source of sources) {
      const view = getBoundsCameraView(deepBounds, camera, source, 'default', config);
      assert.equal(view.mode, 'bounds-centered');
      assert.ok(view.target.distanceTo(new THREE.Vector3(2.47, 46.69, -94.48)) < 1e-9);
      assert.ok(Math.abs(view.position.distanceTo(view.target) - 213.4285) < 1e-9);
    }
    const video = getBoundsCameraView(
      makeBounds([0, 0, -8], [10, 5, 8]),
      camera, { ...model, sourceMediaType: 'video' }, 'y-front', config,
    );
    assert.equal(video.mode, 'bounds-centered');
    assert.deepEqual(video.target.toArray(), [0, 0, -8]);
  });
});

describe('resolveViewerOrientation', () => {
  it('gives actionable explicit hints precedence over conflicting source metadata', () => {
    assert.deepEqual(
      resolveViewerOrientation({
        viewerOrientation: 'default',
        sourceMediaType: 'video',
      }),
      {
        mode: 'default',
        reason: 'explicit-default',
      },
    );
    assert.deepEqual(
      resolveViewerOrientation({
        viewerOrientation: 'y-front',
        sourceMediaType: 'image',
      }),
      {
        mode: 'y-front',
        reason: 'explicit-y-front',
      },
    );
  });

  it('uses trusted image and video source metadata when the hint is unknown or missing', () => {
    assert.deepEqual(
      resolveViewerOrientation({
        viewerOrientation: 'unknown',
        sourceMediaType: 'image',
      }),
      {
        mode: 'default',
        reason: 'source-image',
      },
    );
    assert.deepEqual(
      resolveViewerOrientation({
        sourceMediaType: 'video',
      }),
      {
        mode: 'y-front',
        reason: 'source-video',
      },
    );
  });

  it('uses verified legacy-video evidence only after explicit and source metadata', () => {
    assert.deepEqual(
      resolveViewerOrientation({
        viewerOrientation: 'unknown',
        sourceMediaType: null,
        legacyVideo: true,
      }),
      {
        mode: 'y-front',
        reason: 'legacy-video',
      },
    );
  });

  it('keeps generated models on their existing fallback when context is missing', () => {
    assert.deepEqual(
      resolveViewerOrientation({
        viewerOrientation: 'sideways',
        sourceMediaType: 'mesh',
      }),
      {
        mode: 'default',
        reason: 'unknown-fallback',
      },
    );
    assert.deepEqual(resolveViewerOrientation({}), {
      mode: 'default',
      reason: 'unknown-fallback',
    });
  });

  it('uses the video branch only for unknown external sources, after saved or trusted hints', () => {
    for (const source of ['temporary', 'model-asset-imported'] as const) {
      assert.deepEqual(resolveViewerOrientation({ source, viewerOrientation: 'unknown' }), {
        mode: 'y-front', reason: 'external-fallback',
      });
      assert.equal(resolveViewerOrientation({ source, viewerOrientation: 'default' }).mode, 'default');
      assert.equal(resolveViewerOrientation({ source, sourceMediaType: 'image' }).mode, 'default');
    }
    assert.equal(resolveViewerOrientation({ source: 'model-asset-generated' }).mode, 'default');
  });

  it('does not use flat image bounds as an orientation signal', () => {
    const flatImageContext: ViewerOrientationInput & {
      bounds: { x: number; y: number; z: number };
    } = {
      viewerOrientation: null,
      sourceMediaType: 'image',
      bounds: {
        x: 9.29,
        y: 6.70,
        z: 4.86,
      },
    };

    assert.deepEqual(resolveViewerOrientation(flatImageContext), {
      mode: 'default',
      reason: 'source-image',
    });
  });

  it('keeps stable asset identity and orientation across companion formats', () => {
    const asset: ModelAsset = {
      id: 'asset-stable-id',
      name: 'example',
      source_type: 'video',
      primary_format: 'spz',
      formats: ['ply', 'spz'],
      files: [
        {
          format: 'ply',
          filename: 'example.ply',
          size: 1024,
          url: '/files/outputs/example.ply',
          source_media_type: 'video',
          viewer_orientation: 'y-front',
        },
        {
          format: 'spz',
          filename: 'example.spz',
          size: 512,
          url: '/files/outputs/example.spz',
          source_media_type: 'video',
          viewer_orientation: 'y-front',
        },
      ],
      size: 1536,
      available: true,
      tags: [],
      source_media_type: 'video',
      viewer_orientation: 'y-front',
      viewer_camera: cameraHint,
    };
    const plySource = resolveModelAssetSource(asset, 'ply');
    const spzSource = resolveModelAssetSource(asset, 'spz');
    assert.deepEqual(plySource.viewerCamera, cameraHint);
    assert.deepEqual(spzSource.viewerCamera, cameraHint);

    const plyDescriptor: CurrentModelDescriptor = {
      id: asset.id,
      url: plySource.url ?? '',
      format: plySource.format,
      size: plySource.size,
      source: 'model-asset-generated',
      sourceMediaType: plySource.sourceMediaType,
      viewerOrientation: plySource.viewerOrientation,
    };
    const spzDescriptor: CurrentModelDescriptor = {
      id: asset.id,
      url: spzSource.url ?? '',
      format: spzSource.format,
      size: spzSource.size,
      source: 'model-asset-generated',
      sourceMediaType: spzSource.sourceMediaType,
      viewerOrientation: spzSource.viewerOrientation,
    };

    assert.equal(plyDescriptor.id, spzDescriptor.id);
    assert.deepEqual(
      resolveViewerOrientation(plyDescriptor),
      resolveViewerOrientation(spzDescriptor),
    );
  });
});

describe('viewer runtime isolation', () => {
  it('composes source correction before the saved user rotation without mutating it', () => {
    const savedUserRotation = {
      rotationX: Math.PI / 3,
      rotationY: -Math.PI / 5,
      rotationZ: Math.PI / 7,
    };
    const userQuaternion = new THREE.Quaternion().setFromEuler(new THREE.Euler(
      savedUserRotation.rotationX,
      savedUserRotation.rotationY,
      savedUserRotation.rotationZ,
    ));
    const sourceCorrection = new THREE.Quaternion().setFromAxisAngle(
      new THREE.Vector3(1, 0, 0),
      Math.PI / 2,
    );
    const expected = sourceCorrection.clone().multiply(userQuaternion);

    const actual = composeViewerModelQuaternion(savedUserRotation, 'y-front');

    assert.ok(actual.angleTo(expected) < 1e-10);
    assert.deepEqual(savedUserRotation, {
      rotationX: Math.PI / 3,
      rotationY: -Math.PI / 5,
      rotationZ: Math.PI / 7,
    });
  });

  it('repeatedly derives the same source-corrected orientation without accumulation', () => {
    const userRotation = {
      rotationX: Math.PI,
      rotationY: 0,
      rotationZ: 0,
    };

    const firstReset = composeViewerModelQuaternion(userRotation, 'y-front');
    const repeatedReset = composeViewerModelQuaternion(userRotation, 'y-front');
    const defaultOrientation = composeViewerModelQuaternion(userRotation, 'default');

    assert.ok(firstReset.angleTo(repeatedReset) < 1e-10);
    assert.ok(firstReset.angleTo(defaultOrientation) > 1);
  });

  it('rejects cancelled, superseded, and previous-context load commits', () => {
    const imageContext = {};
    const videoContext = {};
    const currentLoad = {
      cancelled: false,
      generation: 4,
      activeGeneration: 4,
      context: imageContext,
      activeContext: imageContext,
    };

    assert.equal(isViewerLoadCurrent(currentLoad), true);
    assert.equal(isViewerLoadCurrent({ ...currentLoad, cancelled: true }), false);
    assert.equal(isViewerLoadCurrent({ ...currentLoad, activeGeneration: 5 }), false);
    assert.equal(isViewerLoadCurrent({
      ...currentLoad,
      activeContext: videoContext,
    }), false);
    assert.equal(isViewerLoadCurrent({
      ...currentLoad,
      generation: 6,
      activeGeneration: 6,
      context: imageContext,
      activeContext: videoContext,
    }), false);
  });

  it('uses the complete descriptor for switch and companion-format load identity', () => {
    const baseDescriptor: CurrentModelDescriptor = {
      id: 'stable-asset',
      url: '/files/outputs/model.ply',
      format: 'ply',
      size: 1024,
      source: 'model-asset-generated',
      sourceMediaType: 'video',
      viewerOrientation: 'y-front',
    };
    const sameDescriptor = { ...baseDescriptor };
    const companionFormat: CurrentModelDescriptor = {
      ...baseDescriptor,
      url: '/files/outputs/model.spz',
      format: 'spz',
      size: 512,
    };
    const switchedModel: CurrentModelDescriptor = {
      ...baseDescriptor,
      id: 'another-asset',
      sourceMediaType: 'image',
      viewerOrientation: 'default',
    };

    assert.equal(
      getViewerModelLoadKey(baseDescriptor),
      getViewerModelLoadKey(sameDescriptor),
    );
    assert.notEqual(
      getViewerModelLoadKey(baseDescriptor),
      getViewerModelLoadKey(companionFormat),
    );
    assert.notEqual(
      getViewerModelLoadKey(baseDescriptor),
      getViewerModelLoadKey(switchedModel),
    );
    assert.equal(getViewerModelLoadKey(null), null);
    assert.notEqual(getViewerModelLoadKey(baseDescriptor), getViewerModelLoadKey({
      ...baseDescriptor, viewerCamera: cameraHint,
    }));
  });

  it('keeps a saved override stable through image to video to image switching', () => {
    const savedUserRotation = {
      rotationX: Math.PI,
      rotationY: Math.PI / 9,
      rotationZ: 0,
    };
    const imageOrientation = resolveViewerOrientation({
      viewerOrientation: 'default',
      sourceMediaType: 'image',
    });
    const videoOrientation = resolveViewerOrientation({
      viewerOrientation: 'y-front',
      sourceMediaType: 'video',
    });

    const firstImage = composeViewerModelQuaternion(
      savedUserRotation,
      imageOrientation.mode,
    );
    const video = composeViewerModelQuaternion(
      savedUserRotation,
      videoOrientation.mode,
    );
    const reopenedImage = composeViewerModelQuaternion(
      savedUserRotation,
      imageOrientation.mode,
    );

    assert.equal(firstImage.equals(reopenedImage), true);
    assert.ok(firstImage.angleTo(video) > 1);
    assert.deepEqual(savedUserRotation, {
      rotationX: Math.PI,
      rotationY: Math.PI / 9,
      rotationZ: 0,
    });
  });

  it('supersedes a same-descriptor reload without changing stable model identity', () => {
    const descriptor: CurrentModelDescriptor = {
      id: 'stable-asset',
      url: '/files/outputs/model.spz',
      format: 'spz',
      size: 512,
      source: 'model-asset-generated',
      sourceMediaType: 'video',
      viewerOrientation: 'y-front',
    };
    const context = {};
    const firstGeneration = 7;
    const reloadGeneration = getNextModelReloadToken(firstGeneration, true);

    assert.equal(getViewerModelLoadKey(descriptor), getViewerModelLoadKey({
      ...descriptor,
    }));
    assert.equal(reloadGeneration, 8);
    assert.equal(getNextModelReloadToken(reloadGeneration, false), reloadGeneration);
    assert.equal(isViewerLoadCurrent({
      cancelled: false,
      generation: firstGeneration,
      activeGeneration: reloadGeneration,
      context,
      activeContext: context,
    }), false);
    assert.equal(isViewerLoadCurrent({
      cancelled: false,
      generation: reloadGeneration,
      activeGeneration: reloadGeneration,
      context,
      activeContext: context,
    }), true);
  });
});


describe('standalone sharing full-model framing', () => {
  for (const aspect of [0.4, 1, 16 / 9, 4]) {
    for (const direction of [new THREE.Vector3(0, 0, 1), new THREE.Vector3(1, 2, 3)]) {
      it(`keeps all corners visible at aspect ${aspect} and direction ${direction.toArray()}`, () => {
        const bounds = new THREE.Box3(new THREE.Vector3(-8, 2, -30), new THREE.Vector3(12, 6, 20));
        const view = getShareBoundsView(bounds, aspect, 50, direction, new THREE.Vector3(0.2, 1, 0.3))!;
        const camera = new THREE.PerspectiveCamera(view.fov, aspect, 0.0001, 10000);
        camera.position.copy(view.position); camera.up.copy(view.up); camera.lookAt(view.target); camera.updateMatrixWorld(true);
        assert.ok(view.target.distanceTo(new THREE.Vector3(2, 4, -5)) < 1e-8);
        for (const x of [-8, 12]) for (const y of [2, 6]) for (const z of [-30, 20]) {
          const clip = new THREE.Vector3(x, y, z).project(camera);
          assert.ok(Math.abs(clip.x) < 1 && Math.abs(clip.y) < 1 && clip.z > -1 && clip.z < 1);
        }
      });
    }
  }
  it('keeps depth-only models in front of the camera and rejects invalid bounds', () => {
    const bounds = new THREE.Box3(new THREE.Vector3(0, 0, -5), new THREE.Vector3(0, 0, 5));
    const view = getShareBoundsView(bounds, 1, 50)!;
    assert.ok(view.position.z > 5);
    assert.equal(getShareBoundsView(new THREE.Box3(), 1, 50), null);
    assert.equal(getShareBoundsView(bounds, 0, 50), null);
    assert.equal(getShareBoundsView(bounds, 1, NaN), null);
    assert.equal(getShareBoundsView(new THREE.Box3(new THREE.Vector3(NaN, 0, 0), new THREE.Vector3(1, 1, 1)), 1, 50), null);
  });
});
