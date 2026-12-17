import type { SplatMesh, SparkRenderer } from '@sparkjsdev/spark';
import * as THREE from 'three';

type BackgroundPlan = { fraction: number; divisor: number };
type Footprint = { distance: number; area: number; fine: boolean };

const SAMPLE_COUNT = 8192;
const BINS = 32;

// Spend a lower sampling rate only on a small, expensive, mostly diffuse
// prefix of the far-to-near list. Invisible centers still have a rank.
function selectBackground(samples: Footprint[], count: number, pixels: number): BackgroundPlan | null {
  if (!samples.length || pixels <= 0) return null;
  const total = samples.reduce((sum, p) => sum + p.area, 0);
  // Area is the estimated number of fragment invocations before clipping.
  if (total * count / samples.length < pixels * 800) return null;
  samples.sort((a, b) => b.distance - a.distance);
  let area = 0;
  let visible = 0;
  let fine = 0;
  let i = 0;
  for (let bin = 1; bin <= 2; ++bin) {
    const fraction = bin / BINS;
    for (; i < samples.length * fraction; ++i) {
      const point = samples[i];
      if (!point.area) continue;
      area += point.area;
      visible++;
      if (point.fine) fine++;
    }
    if (visible < 64 || area < 0.5 * total || fine > visible * 0.5) continue;
    const divisor = bin > 1 || fine >= visible * 0.25 ? 2 : fine < visible * 0.1 ? 4 : 3;
    return { fraction, divisor };
  }
  return null;
}

function measureBackground(mesh: SplatMesh, camera: THREE.PerspectiveCamera, width: number, height: number) {
  const source = mesh.packedSplats;
  if (!source || source.numSplats < SAMPLE_COUNT) return null;
  camera.updateMatrixWorld();
  const view = new THREE.Matrix4().multiplyMatrices(camera.matrixWorldInverse, mesh.matrixWorld);
  const scale = view.getMaxScaleOnAxis();
  const { elements: projection } = camera.projectionMatrix;
  const focal = 0.5 * height * projection[5] * scale;
  const samples: Footprint[] = [];
  const v = new THREE.Vector3();
  for (let i = 0; i < SAMPLE_COUNT; ++i) {
    const index = Math.floor((i + (i * 0.61803398875 % 1)) * source.numSplats / SAMPLE_COUNT);
    const { center, scales, opacity } = source.getSplat(index);
    v.copy(center).applyMatrix4(view);
    const distance = v.lengthSq();
    if (!Number.isFinite(distance)) return null;
    const z = -v.z;
    let area = 0;
    let fine = false;
    if (opacity > 0 && z > camera.near && z < camera.far
      && Math.abs(v.x * projection[0]) < 1.4 * z && Math.abs(v.y * projection[5]) < 1.4 * z) {
      // Upper estimate using the two largest principal scales. This only
      // selects a budget. Actual projection and clipping stay in Spark.
      const { x: a, y: b, z: c } = scales;
      const major = Math.max(a, b, c);
      const minor = Math.max(Math.min(a, b), Math.min(Math.max(a, b), c));
      const k = Math.sqrt(8) * focal / z;
      area = 4 * Math.min(512, major * k) * Math.min(512, minor * k);
      fine = minor * k < 10;
      if (!Number.isFinite(area)) return null;
    }
    samples.push({ distance, area, fine });
  }
  const plan = selectBackground(samples, source.numSplats, width * height);
  // selectBackground sorts by radial distance before returning a plan.
  return plan && { ...plan, distanceSq: samples[SAMPLE_COUNT / 2].distance };
}

// WebGL2 has no portable base-instance option. Offset only Spark 2's
// ordering lookup. A different shader layout keeps the single-pass path.
function withOrderingOffset(vertex: string): string | null {
  const coord = 'ivec2 orderingCoord = ivec2((gl_InstanceID >> 2) & 4095, gl_InstanceID >> 14);';
  const index = 'texelFetch(ordering, orderingCoord, 0)[gl_InstanceID & 3]';
  if (!vertex.includes(coord) || !vertex.includes(index) || !vertex.includes('void main() {')
    || vertex.includes('firstSplat')) return null;
  const offset = (code: string) => code.replaceAll('gl_InstanceID', '(gl_InstanceID + firstSplat)');
  return vertex.replace(coord, offset).replace(index, offset)
    .replace('void main() {', 'uniform int firstSplat;\nvoid main() {');
}

export function createBackgroundPass(spark: SparkRenderer) {
  const renderer = spark.renderer;
  const geometry = spark.geometry as THREE.InstancedBufferGeometry;
  const first = { value: 0 };
  const shader = withOrderingOffset(spark.material.vertexShader);
  if (shader && geometry.isInstancedBufferGeometry) {
    spark.material.vertexShader = shader;
    spark.material.uniforms.firstSplat = first;
  }

  const viewport = new THREE.Vector4();
  const layer = new THREE.FramebufferTexture(1, 1);
  layer.minFilter = layer.magFilter = THREE.LinearFilter;
  // Copy premultiplied RGBA verbatim. A textured scene background would
  // apply an additional output color transform.
  const copy = new THREE.ShaderMaterial({
    uniforms: { layer: { value: layer } },
    vertexShader: 'varying vec2 coord; void main(){ coord = uv; gl_Position = vec4(position.xy, 0., 1.); }',
    fragmentShader: 'uniform sampler2D layer; varying vec2 coord; void main(){ gl_FragColor = texture2D(layer, coord); }',
    blending: THREE.NoBlending, depthTest: false, depthWrite: false,
  });
  const quad = new THREE.Mesh(new THREE.PlaneGeometry(2, 2), copy);
  quad.frustumCulled = false;
  // Submit compilation before the first drag, while the model is loading.
  if (shader) renderer.compile(quad, new THREE.Camera());
  let plan: BackgroundPlan | null = null;
  let cached: ReturnType<typeof measureBackground> = null;
  let meshId = -1;
  let width = 0;
  let height = 0;
  let focal = 0;
  const transform = new THREE.Matrix4();
  const position = new THREE.Vector3();
  const rotation = new THREE.Quaternion();

  function select(mesh: SplatMesh | null, camera: THREE.PerspectiveCamera, canMeasure: boolean, prepareOnly = false) {
    plan = null;
    if (!mesh || !shader || !geometry.isInstancedBufferGeometry || !spark.sortRadial || !spark.premultipliedAlpha
      || !renderer.autoClear || renderer.xr.isPresenting || renderer.getRenderTarget() || spark.target
      || spark.activeSplats !== mesh.numSplats) return false;

    // Reuse an expensive view across gestures, including a pause for shader
    // compilation. Re-evaluate after a significant change in composition.
    const canvas = renderer.domElement;
    const nextFocal = camera.projectionMatrix.elements[5];
    if (meshId !== mesh.id || width !== canvas.width || height !== canvas.height
      || !transform.equals(mesh.matrixWorld) || Math.abs(rotation.dot(camera.quaternion)) < 0.98
      || Math.abs(nextFocal / focal - 1) > 0.2
      || position.distanceToSquared(camera.position) > (cached?.distanceSq ?? 1) * 0.09) {
      if (!canMeasure) return false;
      meshId = mesh.id;
      width = canvas.width;
      height = canvas.height;
      transform.copy(mesh.matrixWorld);
      rotation.copy(camera.quaternion);
      position.copy(camera.position);
      focal = nextFocal;
      cached = measureBackground(mesh, camera, width, height);
      if (cached) {
        const w = Math.ceil(width / cached.divisor);
        const h = Math.ceil(height / cached.divisor);
        if (layer.image.width !== w || layer.image.height !== h) {
          layer.dispose();
          layer.image = { width: w, height: h };
          layer.needsUpdate = true;
          renderer.initTexture(layer);
        }
      }
    }
    if (!prepareOnly) plan = cached;
    return !!plan;
  }

  function render(scene: THREE.Scene, camera: THREE.PerspectiveCamera) {
    if (!plan || scene.background) {
      renderer.render(scene, camera);
      return;
    }
    const cut = Math.floor(spark.activeSplats * plan.fraction);
    const { width: w, height: h } = layer.image;
    renderer.getViewport(viewport);
    const ratio = renderer.getPixelRatio();
    const before = spark.onBeforeRender;
    const clear = renderer.autoClear;
    const update = spark.autoUpdate;
    try {
      // Keep the original projection, pixel radii and filter. Only the
      // raster grid of the far pass changes. Each sorted point draws once.
      spark.onBeforeRender = function (gl, world, eye) {
        before.call(this, gl, world, eye);
        geometry.instanceCount = first.value ? this.activeSplats - cut : cut;
        this.material.uniformsNeedUpdate = true;
      };
      // Use the canvas itself as scratch space. A separate render target
      // forces Three to compile another Spark shader on the first drag.
      renderer.setViewport(0, 0, w / ratio, h / ratio);
      renderer.render(scene, camera);
      renderer.copyFramebufferToTexture(layer);
      renderer.setViewport(viewport);
      renderer.render(quad, camera);
      renderer.autoClear = false;
      spark.autoUpdate = false;
      first.value = cut;
      renderer.render(scene, camera);
    } finally {
      spark.onBeforeRender = before;
      spark.autoUpdate = update;
      geometry.instanceCount = spark.activeSplats;
      first.value = 0;
      spark.material.uniformsNeedUpdate = true;
      renderer.autoClear = clear;
      renderer.setViewport(viewport);
    }
  }

  return {
    select, render,
    dispose() { layer.dispose(); copy.dispose(); quad.geometry.dispose(); },
  };
}
