// 3D operating picture, drawn as a holographic chart over the CSS "abyss" background:
// contour-line seabed, radar sweep from the surface station, acoustic links with moving
// data packets, glowing vehicles in their identity colour with a beam up to the surface,
// and a floating data card per vehicle. Everything is drawn from the API's data.

import {useEffect, useMemo, useRef} from 'react';
import type {CSSProperties} from 'react';
import * as THREE from 'three';
import {OrbitControls} from 'three/examples/jsm/controls/OrbitControls.js';
import type {AssetRow, Freshness, ReplayView, Seabed, Snapshot, TaskStatus} from './api';
import {freshnessInfo} from './labels';

const S = 0.1; // scene units per metre
const VEX = 2.5; // vertical exaggeration
const LANE_ALTITUDE_M = 12;
const MAX_LAND_M = 15; // hills are cut off: they would hide the vehicles behind them

const STATUS_HEX = {ok: 0x2ff3ff, warn: 0xffb547, bad: 0xff3d71, dim: 0x7aa3ba};
const statusColor = (f: Freshness) => STATUS_HEX[freshnessInfo(f).tone];
const hex = (s: string) => new THREE.Color(s);

const toScene = (e: number, n: number, u: number) => new THREE.Vector3(e * S, u * S * VEX, -n * S);

function depthAt(sb: Seabed, e: number, n: number): number {
  const fi = Math.min(Math.max((e - sb.e0) / sb.step, 0), sb.ne - 1.001);
  const fj = Math.min(Math.max((n - sb.n0) / sb.step, 0), sb.nn - 1.001);
  const i = Math.floor(fi);
  const j = Math.floor(fj);
  const a = fi - i;
  const b = fj - j;
  const d = (y: number, x: number) => sb.depth_m[y][x] ?? sb.source.assumed_m ?? 0;
  return (
    d(j, i) * (1 - a) * (1 - b) + d(j, i + 1) * a * (1 - b) + d(j + 1, i) * (1 - a) * b + d(j + 1, i + 1) * a * b
  );
}

function circlePoints(r: number, n = 96): THREE.Vector3[] {
  return Array.from({length: n}, (_, k) => {
    const a = (k / n) * Math.PI * 2;
    return new THREE.Vector3(Math.cos(a) * r, 0, Math.sin(a) * r);
  });
}

function glowTexture(): THREE.Texture {
  const c = document.createElement('canvas');
  c.width = c.height = 64;
  const g = c.getContext('2d');
  if (g) {
    const grad = g.createRadialGradient(32, 32, 0, 32, 32, 32);
    grad.addColorStop(0, 'rgba(255,255,255,1)');
    grad.addColorStop(0.25, 'rgba(255,255,255,0.45)');
    grad.addColorStop(1, 'rgba(255,255,255,0)');
    g.fillStyle = grad;
    g.fillRect(0, 0, 64, 64);
  }
  return new THREE.CanvasTexture(c);
}

// ---- seabed: depth contours by fragment shader -------------------------------------------
const SEABED_VERT = /* glsl */ `
attribute float aDepth;
attribute float aKnown;
varying float vDepth;
varying float vKnown;
varying float vShade;
varying vec2 vXZ;
void main() {
  vDepth = aDepth;
  vKnown = aKnown;
  vXZ = position.xz;
  vec3 n = normalize(normal);
  vShade = clamp(dot(n, normalize(vec3(-0.5, 0.8, 0.35))), 0.0, 1.0);
  gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
}`;
const SEABED_FRAG = /* glsl */ `
uniform float uMin;
uniform float uMax;
uniform vec2 uCenter;
uniform float uRadius;
uniform vec3 uShallow;
uniform vec3 uDeep;
uniform vec3 uLine;
uniform vec3 uLand;
uniform vec3 uUnknown;
varying float vDepth;
varying float vKnown;
varying float vShade;
varying vec2 vXZ;
float contour(float d, float step) {
  float x = d / step;
  float w = fwidth(x);
  float g = abs(fract(x - 0.5) - 0.5) / max(w, 1e-4);
  return 1.0 - clamp(g, 0.0, 1.0);
}
void main() {
  float t = clamp((vDepth - uMin) / max(uMax - uMin, 1.0), 0.0, 1.0);
  vec3 base = mix(uShallow, uDeep, t) * (0.55 + 0.6 * vShade);
  float minor = contour(vDepth, 4.0);
  float major = contour(vDepth, 20.0);
  vec3 col = base + uLine * (minor * 0.38 + major * 0.75);
  // land: pale, with a bright shoreline
  float shore = 1.0 - clamp(abs(vDepth) / max(fwidth(vDepth) * 1.6, 1e-4), 0.0, 1.0);
  vec3 land = uLand * (0.45 + 0.75 * vShade) + uLine * minor * 0.1;
  col = mix(col, land, step(vDepth, 0.0)) + uLine * shore * 0.9;
  // not on the chart: amber hatching, so that it never looks like surveyed water
  float hatch = step(0.82, fract((vXZ.x + vXZ.y) / 3.0));
  col = mix(uUnknown * (0.12 + 0.5 * hatch), col, step(0.999, vKnown));
  float r = distance(vXZ, uCenter) / uRadius;
  float a = (1.0 - smoothstep(0.62, 1.0, r)) * 0.95;
  gl_FragColor = vec4(col, a);
}`;

function makeSeabed(sb: Seabed): THREE.Mesh {
  const pos: number[] = [];
  const depth: number[] = [];
  const known: number[] = [];
  for (let j = 0; j < sb.nn; j++) {
    for (let i = 0; i < sb.ne; i++) {
      const at = sb.depth_m[j][i];
      const d = Math.max(at ?? sb.source.assumed_m ?? 0, -MAX_LAND_M);
      known.push(at === null ? 0 : 1);
      const v = toScene(sb.e0 + i * sb.step, sb.n0 + j * sb.step, -d);
      pos.push(v.x, v.y, v.z);
      depth.push(d);
    }
  }
  const idx: number[] = [];
  for (let j = 0; j < sb.nn - 1; j++) {
    for (let i = 0; i < sb.ne - 1; i++) {
      const a = j * sb.ne + i;
      idx.push(a, a + 1, a + sb.ne, a + 1, a + sb.ne + 1, a + sb.ne); // faces up, for the shading
    }
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('aDepth', new THREE.Float32BufferAttribute(depth, 1));
  g.setAttribute('aKnown', new THREE.Float32BufferAttribute(known, 1));
  g.setIndex(idx);
  g.computeVertexNormals();
  const flat = depth.map((d) => Math.max(d, 0));
  const w = (sb.ne - 1) * sb.step * S;
  const h = (sb.nn - 1) * sb.step * S;
  const mat = new THREE.ShaderMaterial({
    vertexShader: SEABED_VERT,
    fragmentShader: SEABED_FRAG,
    transparent: true,
    side: THREE.DoubleSide,
    uniforms: {
      uMin: {value: Math.min(...flat)},
      uMax: {value: Math.max(...flat)},
      uCenter: {value: new THREE.Vector2(sb.e0 * S + w / 2, -(sb.n0 * S + h / 2))},
      uRadius: {value: Math.max(w, h) * 0.5},
      uShallow: {value: new THREE.Color(0x0e5d78)},
      uDeep: {value: new THREE.Color(0x03111f)},
      uLine: {value: new THREE.Color(0x2ff3ff)},
      uLand: {value: new THREE.Color(0x9db8c4)},
      uUnknown: {value: new THREE.Color(0xffb547)},
    },
  });
  return new THREE.Mesh(g, mat);
}

function makeSweep(radius: number): THREE.Mesh {
  const N = 40;
  const span = 1.1; // radians
  const pos: number[] = [0, 0, 0];
  const t: number[] = [0.2];
  for (let i = 0; i <= N; i++) {
    const a = -(i / N) * span;
    pos.push(Math.cos(a) * radius, 0, Math.sin(a) * radius);
    t.push(1 - i / N);
  }
  const idx: number[] = [];
  for (let i = 1; i <= N; i++) idx.push(0, i, i + 1);
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('aT', new THREE.Float32BufferAttribute(t, 1));
  g.setIndex(idx);
  return new THREE.Mesh(
    g,
    new THREE.ShaderMaterial({
      transparent: true,
      depthWrite: false,
      side: THREE.DoubleSide,
      blending: THREE.AdditiveBlending,
      uniforms: {uColor: {value: new THREE.Color(0x2ff3ff)}},
      vertexShader: 'attribute float aT; varying float vT; void main(){ vT = aT; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }',
      fragmentShader: 'uniform vec3 uColor; varying float vT; void main(){ gl_FragColor = vec4(uColor, pow(vT, 2.4) * 0.34); }',
    }),
  );
}

interface VehicleObj {
  group: THREE.Group;
  body: THREE.Mesh;
  glow: THREE.Sprite;
  halo: THREE.Mesh;
  ring: THREE.LineLoop;
  select: THREE.LineLoop;
  beam: THREE.Line;
  surface: THREE.LineLoop;
  trail: THREE.Line;
  trailPts: THREE.Vector3[];
  ghost: THREE.Mesh;
  link: THREE.Line;
  curve: THREE.QuadraticBezierCurve3 | null;
  card: THREE.Vector3;
}

interface Ctx {
  renderer: THREE.WebGLRenderer;
  scene: THREE.Scene;
  camera: THREE.PerspectiveCamera;
  controls: OrbitControls;
  world: THREE.Group;
  lanes: THREE.Group;
  vehicles: Map<string, VehicleObj>;
  raycaster: THREE.Raycaster;
  glow: THREE.Texture;
  sweep: THREE.Mesh | null;
  snow: THREE.Points | null;
  packets: THREE.Points;
  station: THREE.Vector3;
  frame: number;
  laneSig: string;
  worldSig: string;
}

/** Look at the survey area from the south-west, from as far as its size needs. */
function frameArea(ctx: Ctx, a: Snapshot['area'], charted: boolean) {
  const size = Math.max((a.e_max - a.e_min) / 1200, (a.n_max - a.n_min) / 800);
  const zoom = Math.min(Math.max(size, 0.6), 4) * (charted ? 1.5 : 1); // with a chart, take in the coast
  const mid = toScene((a.e_min + a.e_max) / 2, (a.n_min + a.n_max) / 2, 0);
  ctx.controls.target.set(mid.x, -14 * zoom, mid.z);
  ctx.camera.position.set(mid.x - 88 * zoom, 66 * zoom, mid.z + 98 * zoom);
  ctx.controls.update();
}

function buildWorld(ctx: Ctx, snap: Snapshot, sb: Seabed) {
  clearGroup(ctx.world);
  ctx.world.add(makeSeabed(sb));

  const w = (sb.ne - 1) * sb.step * S;
  const h = (sb.nn - 1) * sb.step * S;
  const cx = sb.e0 * S + w / 2;
  const cz = -(sb.n0 * S + h / 2);

  // sea-surface grid
  const grid = new THREE.GridHelper(Math.max(w, h) * 1.25, 30, 0x1b6e86, 0x103c52);
  (grid.material as THREE.Material).transparent = true;
  (grid.material as THREE.Material).opacity = 0.32;
  grid.position.set(cx, 0, cz);
  ctx.world.add(grid);

  // survey area outline with corner ticks
  const a = snap.area;
  const corners = [
    toScene(a.e_min, a.n_min, -0.5),
    toScene(a.e_max, a.n_min, -0.5),
    toScene(a.e_max, a.n_max, -0.5),
    toScene(a.e_min, a.n_max, -0.5),
  ];
  ctx.world.add(
    new THREE.LineLoop(
      new THREE.BufferGeometry().setFromPoints(corners),
      new THREE.LineBasicMaterial({color: 0x2ff3ff, transparent: true, opacity: 0.55}),
    ),
  );

  // acoustic coverage around the station + radar sweep
  const cv = snap.coverage;
  const acoustic = (cv.range_m.AUV ?? 800) * S;
  const st = toScene(cv.station_e, cv.station_n, -0.5);
  ctx.station = toScene(cv.station_e, cv.station_n, 0.4);
  const ring = new THREE.LineLoop(
    new THREE.BufferGeometry().setFromPoints(circlePoints(acoustic, 160)),
    new THREE.LineDashedMaterial({color: 0x2ff3ff, dashSize: 2.2, gapSize: 1.6, transparent: true, opacity: 0.8}),
  );
  ring.computeLineDistances();
  ring.position.copy(st);
  const inner = new THREE.LineLoop(
    new THREE.BufferGeometry().setFromPoints(circlePoints(acoustic * 0.5, 120)),
    new THREE.LineBasicMaterial({color: 0x2ff3ff, transparent: true, opacity: 0.16}),
  );
  inner.position.copy(st);
  const disc = new THREE.Mesh(
    new THREE.CircleGeometry(acoustic, 96).rotateX(-Math.PI / 2),
    new THREE.MeshBasicMaterial({color: 0x2ff3ff, transparent: true, opacity: 0.035, depthWrite: false}),
  );
  disc.position.copy(st);
  const sweep = makeSweep(acoustic);
  sweep.position.copy(st);
  ctx.sweep = sweep;
  const station = new THREE.Mesh(
    new THREE.OctahedronGeometry(1.5),
    new THREE.MeshBasicMaterial({color: 0xdcf6ff}),
  );
  station.position.copy(ctx.station);
  const stGlow = new THREE.Sprite(
    new THREE.SpriteMaterial({map: ctx.glow, color: 0x2ff3ff, blending: THREE.AdditiveBlending, depthWrite: false, transparent: true}),
  );
  stGlow.scale.set(12, 12, 1);
  stGlow.position.copy(ctx.station);
  ctx.world.add(ring, inner, disc, sweep, station, stGlow);

  // marine snow
  const N = 420;
  const p = new Float32Array(N * 3);
  for (let i = 0; i < N; i++) {
    p[i * 3] = cx + (Math.random() - 0.5) * w * 1.1;
    p[i * 3 + 1] = -Math.random() * 20;
    p[i * 3 + 2] = cz + (Math.random() - 0.5) * h * 1.1;
  }
  const sg = new THREE.BufferGeometry();
  sg.setAttribute('position', new THREE.BufferAttribute(p, 3));
  const snow = new THREE.Points(
    sg,
    new THREE.PointsMaterial({color: 0x9fe9ff, size: 0.28, transparent: true, opacity: 0.45, depthWrite: false}),
  );
  ctx.snow = snow;
  ctx.world.add(snow);
}

function laneColor(status: TaskStatus, unit: THREE.Color): {color: THREE.Color; opacity: number} {
  switch (status) {
    case 'PLANNED':
      return {color: new THREE.Color(0x3d6a85), opacity: 0.55};
    case 'ASSIGNED':
      return {color: unit.clone().multiplyScalar(0.8), opacity: 0.5};
    case 'ACTIVE':
      return {color: unit.clone().lerp(new THREE.Color(0xffffff), 0.35), opacity: 1};
    case 'DONE':
      return {color: unit.clone(), opacity: 0.95};
    case 'ORPHANED':
      return {color: new THREE.Color(0xffb547), opacity: 0.95};
  }
}

/** Remove everything in a group and free its GPU memory (shared textures stay). */
function clearGroup(g: THREE.Group) {
  g.traverse((o) => {
    const m = o as THREE.Mesh;
    m.geometry?.dispose();
    const mat = m.material as THREE.Material | THREE.Material[] | undefined;
    for (const x of Array.isArray(mat) ? mat : mat ? [mat] : []) x.dispose();
  });
  g.clear();
}

function buildLanes(
  ctx: Ctx,
  tasks: {task_id: string; assignee: string | null; status: TaskStatus; lane?: number[][]}[],
  sb: Seabed,
  colors: Map<string, string>,
) {
  clearGroup(ctx.lanes);
  for (const t of tasks) {
    if (!t.lane || t.lane.length < 2) continue;
    const [a, b] = [t.lane[0], t.lane[t.lane.length - 1]];
    const len = Math.hypot(b[0] - a[0], b[1] - a[1]);
    const n = Math.max(2, Math.ceil(len / 20));
    const pts: THREE.Vector3[] = [];
    for (let k = 0; k <= n; k++) {
      const e = a[0] + ((b[0] - a[0]) * k) / n;
      const nn = a[1] + ((b[1] - a[1]) * k) / n;
      pts.push(toScene(e, nn, -Math.max(depthAt(sb, e, nn) - LANE_ALTITUDE_M, 0.5)));
    }
    const unit = hex((t.assignee && colors.get(t.assignee)) || '#7aa3ba');
    const {color, opacity} = laneColor(t.status, unit);
    const geo = new THREE.BufferGeometry().setFromPoints(pts);
    const mat = new THREE.LineBasicMaterial({color, transparent: true, opacity});
    const line = new THREE.Line(geo, mat);
    ctx.lanes.add(line);
    if (t.status === 'ACTIVE' || t.status === 'DONE') {
      // a soft halo line a little above, to make progress read as "lit"
      const halo = new THREE.Line(
        geo,
        new THREE.LineBasicMaterial({color, transparent: true, opacity: 0.25, blending: THREE.AdditiveBlending}),
      );
      halo.position.y = 0.18;
      ctx.lanes.add(halo);
    }
  }
}

function makeVehicle(a: {asset_id: string; kind: string}, color: string, ctx: Ctx): VehicleObj {
  const c = hex(color);
  const group = new THREE.Group();
  let geo: THREE.BufferGeometry;
  if (a.kind === 'BUOY') geo = new THREE.SphereGeometry(1.0, 20, 14);
  else if (a.kind === 'USV') geo = new THREE.BoxGeometry(2.0, 0.9, 4.4);
  else {
    geo = new THREE.ConeGeometry(1.1, 4.6, 14);
    geo.rotateX(-Math.PI / 2); // tip toward -z (north)
  }
  const body = new THREE.Mesh(geo, new THREE.MeshBasicMaterial({color: c}));
  body.userData.assetId = a.asset_id;
  const wire = new THREE.LineSegments(
    new THREE.EdgesGeometry(geo),
    new THREE.LineBasicMaterial({color: 0xffffff, transparent: true, opacity: 0.55}),
  );
  const glow = new THREE.Sprite(
    new THREE.SpriteMaterial({map: ctx.glow, color: c, blending: THREE.AdditiveBlending, depthWrite: false, transparent: true, opacity: 0.9}),
  );
  glow.scale.set(9, 9, 1);

  const halo = new THREE.Mesh(
    new THREE.CircleGeometry(1, 64).rotateX(-Math.PI / 2),
    new THREE.MeshBasicMaterial({color: 0x2ff3ff, transparent: true, opacity: 0.1, depthWrite: false}),
  );
  const ring = new THREE.LineLoop(
    new THREE.BufferGeometry().setFromPoints(circlePoints(1, 64)),
    new THREE.LineBasicMaterial({color: 0x2ff3ff, transparent: true, opacity: 0.85}),
  );
  const select = new THREE.LineLoop(
    new THREE.BufferGeometry().setFromPoints(circlePoints(3.6, 64)),
    new THREE.LineBasicMaterial({color: c}),
  );
  select.visible = false;
  const beam = new THREE.Line(
    new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(0, 0, 0), new THREE.Vector3(0, 1, 0)]),
    new THREE.LineBasicMaterial({color: c, transparent: true, opacity: 0.4}),
  );
  const surface = new THREE.LineLoop(
    new THREE.BufferGeometry().setFromPoints(circlePoints(1.6, 40)),
    new THREE.LineBasicMaterial({color: c, transparent: true, opacity: 0.7}),
  );
  group.add(body, wire, glow, halo, ring, select, beam, surface);

  const trail = new THREE.Line(
    new THREE.BufferGeometry(),
    new THREE.LineBasicMaterial({color: c, transparent: true, opacity: 0.5}),
  );
  const ghost = new THREE.Mesh(
    new THREE.SphereGeometry(1, 12, 8),
    new THREE.MeshBasicMaterial({color: 0xffffff, wireframe: true, transparent: true, opacity: 0.6}),
  );
  ghost.visible = false;
  const link = new THREE.Line(
    new THREE.BufferGeometry(),
    new THREE.LineBasicMaterial({color: 0x2ff3ff, transparent: true, opacity: 0.38}),
  );
  link.visible = false;
  link.frustumCulled = false; // its points move, the cached bounds would not
  ctx.scene.add(group, trail, ghost, link);
  return {group, body, glow, halo, ring, select, beam, surface, trail, trailPts: [], ghost, link, curve: null, card: new THREE.Vector3()};
}

export interface SceneRow {
  id: string;
  kind: string;
  freshness: Freshness;
  est: AssetRow['est'];
}

interface Props {
  snap: Snapshot | null;
  seabed: Seabed | null;
  replay: ReplayView | null;
  showTruth: boolean;
  selected: string | null;
  colors: Map<string, string>;
  onSelect: (id: string | null) => void;
}

const PACKETS_PER_LINK = 3;
const MAX_LINKS = 12;

export default function Scene3D({snap, seabed, replay, showTruth, selected, colors, onSelect}: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const ctxRef = useRef<Ctx | null>(null);
  const selectRef = useRef(onSelect);
  const cardRefs = useRef(new Map<string, HTMLElement>());
  const stationRef = useRef<HTMLElement | null>(null);
  const colorsRef = useRef(colors);
  useEffect(() => {
    selectRef.current = onSelect;
    colorsRef.current = colors;
  }, [onSelect, colors]);

  const assetById = useMemo(() => new Map((snap?.assets ?? []).map((a) => [a.asset_id, a])), [snap]);
  const rows: SceneRow[] = useMemo(() => {
    if (!snap) return [];
    if (replay)
      return replay.assets.map((a) => ({
        id: a.asset_id,
        kind: assetById.get(a.asset_id)?.kind ?? 'AUV',
        freshness: a.freshness,
        est: a.est,
      }));
    return snap.assets.map((a) => ({id: a.asset_id, kind: a.kind, freshness: a.freshness, est: a.est}));
  }, [snap, replay, assetById]);

  // one-time scene setup
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const renderer = new THREE.WebGLRenderer({canvas, antialias: true, alpha: true, preserveDrawingBuffer: true});
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.setClearColor(0x000000, 0);
    const scene = new THREE.Scene();
    scene.fog = new THREE.FogExp2(0x04121f, 0.0032);
    const camera = new THREE.PerspectiveCamera(46, 1, 0.5, 2000);
    camera.position.set(-88, 66, 58); // until the area is known: see frameArea
    const controls = new OrbitControls(camera, canvas);
    controls.enableDamping = true;
    controls.dampingFactor = 0.07;
    controls.maxPolarAngle = Math.PI * 0.49;
    controls.minDistance = 25;
    controls.maxDistance = 900;
    controls.update();
    const world = new THREE.Group();
    const lanes = new THREE.Group();
    scene.add(world, lanes);

    const packets = new THREE.Points(
      new THREE.BufferGeometry().setAttribute('position', new THREE.Float32BufferAttribute(new Float32Array(MAX_LINKS * PACKETS_PER_LINK * 3), 3)),
      new THREE.PointsMaterial({color: 0xdcf6ff, size: 1.3, transparent: true, opacity: 0.95, depthWrite: false, blending: THREE.AdditiveBlending}),
    );
    packets.frustumCulled = false;
    scene.add(packets);

    const ctx: Ctx = {
      renderer, scene, camera, controls, world, lanes,
      vehicles: new Map(), raycaster: new THREE.Raycaster(), glow: glowTexture(),
      sweep: null, snow: null, packets, station: new THREE.Vector3(0, 0.4, 10),
      frame: 0, laneSig: '', worldSig: '',
    };
    ctxRef.current = ctx;

    const resize = () => {
      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      if (w === 0 || h === 0) return;
      renderer.setSize(w, h, false);
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
    };
    const ro = new ResizeObserver(resize);
    ro.observe(canvas);
    resize();

    let downAt = {x: 0, y: 0};
    const onDown = (ev: PointerEvent) => (downAt = {x: ev.clientX, y: ev.clientY});
    const onUp = (ev: PointerEvent) => {
      if (Math.hypot(ev.clientX - downAt.x, ev.clientY - downAt.y) > 4) return; // a drag, not a click
      const r = canvas.getBoundingClientRect();
      const ndc = new THREE.Vector2(((ev.clientX - r.left) / r.width) * 2 - 1, -((ev.clientY - r.top) / r.height) * 2 + 1);
      ctx.raycaster.setFromCamera(ndc, camera);
      const bodies = [...ctx.vehicles.values()].map((v) => v.body);
      const hit = ctx.raycaster.intersectObjects(bodies, false)[0];
      selectRef.current((hit?.object.userData.assetId as string | undefined) ?? null);
    };
    canvas.addEventListener('pointerdown', onDown);
    canvas.addEventListener('pointerup', onUp);

    const clock = new THREE.Clock();
    const tmp = new THREE.Vector3();
    const project = (el: HTMLElement | undefined, p: THREE.Vector3, w: number, h: number, mode: 'above' | 'below') => {
      if (!el) return;
      tmp.copy(p).project(camera);
      if (tmp.z > 1) {
        el.style.visibility = 'hidden';
        return;
      }
      el.style.visibility = 'visible';
      const x = (tmp.x * 0.5 + 0.5) * w;
      const y = (-tmp.y * 0.5 + 0.5) * h;
      el.style.transform =
        mode === 'above' ? `translate(${x.toFixed(1)}px, ${y.toFixed(1)}px) translate(-50%, -100%)` : `translate(${x.toFixed(1)}px, ${y.toFixed(1)}px) translate(14px, -50%)`;
    };

    const loop = () => {
      ctx.frame = requestAnimationFrame(loop);
      const t = clock.getElapsedTime();
      controls.update();
      if (ctx.sweep) ctx.sweep.rotation.y = -t * 0.9;
      if (ctx.snow) {
        const a = ctx.snow.geometry.getAttribute('position') as THREE.BufferAttribute;
        for (let i = 0; i < a.count; i++) {
          let y = a.getY(i) - 0.012;
          if (y < -20) y = 0;
          a.setY(i, y);
          a.setX(i, a.getX(i) + Math.sin(t * 0.3 + i) * 0.004);
        }
        a.needsUpdate = true;
      }
      // data packets riding the acoustic links
      const pp = ctx.packets.geometry.getAttribute('position') as THREE.BufferAttribute;
      let k = 0;
      for (const v of ctx.vehicles.values()) {
        if (!v.curve || !v.link.visible || k >= MAX_LINKS) continue;
        for (let m = 0; m < PACKETS_PER_LINK; m++) {
          const u = (t * 0.35 + m / PACKETS_PER_LINK + k * 0.13) % 1;
          const p = v.curve.getPoint(u);
          pp.setXYZ(k * PACKETS_PER_LINK + m, p.x, p.y, p.z);
        }
        k++;
      }
      for (let i = k * PACKETS_PER_LINK; i < MAX_LINKS * PACKETS_PER_LINK; i++) pp.setXYZ(i, 0, 9999, 0);
      pp.needsUpdate = true;
      for (const v of ctx.vehicles.values()) {
        v.glow.material.opacity = 0.75 + Math.sin(t * 2.2) * 0.15;
      }

      renderer.render(scene, camera);

      // floating cards follow their vehicles
      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      for (const [id, v] of ctx.vehicles) {
        v.card.copy(v.group.position).y += 4.6;
        project(cardRefs.current.get(id), v.card, w, h, 'above');
        const el = cardRefs.current.get(id);
        if (el && !v.group.visible) el.style.visibility = 'hidden';
      }
      project(stationRef.current ?? undefined, ctx.station, w, h, 'below');
    };
    loop();

    return () => {
      cancelAnimationFrame(ctx.frame);
      ro.disconnect();
      canvas.removeEventListener('pointerdown', onDown);
      canvas.removeEventListener('pointerup', onUp);
      controls.dispose();
      ctx.glow.dispose();
      scene.traverse((o) => {
        const m = o as THREE.Mesh;
        m.geometry?.dispose();
        const mat = m.material as THREE.Material | THREE.Material[] | undefined;
        if (Array.isArray(mat)) mat.forEach((x) => x.dispose());
        else mat?.dispose();
      });
      renderer.dispose();
      ctxRef.current = null;
    };
  }, []);

  // static world: seabed, coverage, survey area
  useEffect(() => {
    const ctx = ctxRef.current;
    if (!ctx || !snap || !seabed) return;
    const sig = `${snap.scenario}|${seabed.ne}x${seabed.nn}`;
    if (sig === ctx.worldSig) return;
    ctx.worldSig = sig;
    buildWorld(ctx, snap, seabed);
    frameArea(ctx, snap.area, seabed.source.kind === 'chart');
    ctx.laneSig = '';
  }, [snap, seabed]);

  // lanes follow task status and assignee
  const laneLookup = useRef(new Map<string, number[][]>());
  useEffect(() => {
    const ctx = ctxRef.current;
    if (!ctx || !snap || !seabed) return;
    for (const t of snap.tasks) if (t.lane) laneLookup.current.set(t.task_id, t.lane);
    const tasks = (replay ? replay.tasks : snap.tasks).map((t) => ({...t, lane: laneLookup.current.get(t.task_id)}));
    const sig = tasks.map((t) => `${t.task_id}:${t.status}:${t.assignee}`).join(',') + `|${[...colors.values()].join('')}`;
    if (sig === ctx.laneSig) return;
    ctx.laneSig = sig;
    buildLanes(ctx, tasks, seabed, colors);
  }, [snap, seabed, replay, colors]);

  // vehicles
  useEffect(() => {
    const ctx = ctxRef.current;
    if (!ctx || !snap) return;
    const seen = new Set<string>();
    for (const r of rows) {
      seen.add(r.id);
      const color = colorsRef.current.get(r.id) ?? '#9fe9ff';
      let v = ctx.vehicles.get(r.id);
      if (!v) {
        v = makeVehicle({asset_id: r.id, kind: r.kind}, color, ctx);
        ctx.vehicles.set(r.id, v);
      }
      const status = statusColor(r.freshness);
      (v.halo.material as THREE.MeshBasicMaterial).color.setHex(status);
      (v.ring.material as THREE.LineBasicMaterial).color.setHex(status);
      (v.link.material as THREE.LineBasicMaterial).color.setHex(status);
      v.group.visible = r.est !== null;
      v.select.visible = r.id === selected;
      v.surface.visible = true;
      if (!r.est) {
        v.link.visible = false;
        continue;
      }
      const p = toScene(r.est.e, r.est.n, r.est.u);
      v.group.position.copy(p);
      const rr = Math.max(r.est.r95 * S, 0.5);
      v.halo.scale.set(rr, 1, rr);
      v.ring.scale.set(rr, 1, rr);
      v.beam.scale.y = -p.y;
      v.surface.position.y = -p.y;
      // the replay view has no heading or battery: do not show today's in yesterday's picture
      const heading = replay ? null : assetById.get(r.id)?.heading_deg;
      if (heading != null) v.group.rotation.y = -THREE.MathUtils.degToRad(heading);

      // acoustic link from the station while the vehicle is heard
      const heard = r.freshness === 'LIVE' || r.freshness === 'STALE';
      v.link.visible = heard;
      if (heard) {
        const mid = ctx.station.clone().lerp(p, 0.5);
        mid.y = Math.min(2.5, Math.max(mid.y, p.y) + ctx.station.distanceTo(p) * 0.22);
        v.curve = new THREE.QuadraticBezierCurve3(ctx.station.clone(), mid, p.clone());
        v.link.geometry.setFromPoints(v.curve.getPoints(32));
      } else {
        v.curve = null;
      }

      if (replay) {
        v.trailPts = [];
        v.trail.visible = false;
      } else {
        v.trail.visible = true;
        const last = v.trailPts[v.trailPts.length - 1];
        if (!last || last.distanceTo(p) > 0.4) {
          v.trailPts.push(p.clone());
          if (v.trailPts.length > 400) v.trailPts.shift();
          // a geometry keeps the length it was first given: a longer trail needs a new one
          v.trail.geometry.dispose();
          v.trail.geometry = new THREE.BufferGeometry().setFromPoints(v.trailPts);
        }
      }
      const truth = snap.sim_truth?.[r.id];
      v.ghost.visible = showTruth && !!truth;
      if (truth) {
        v.ghost.position.copy(toScene(truth.e, truth.n, truth.u));
        (v.ghost.material as THREE.MeshBasicMaterial).color.setHex(truth.failed ? 0xff3d71 : 0xffffff);
      }
    }
    for (const [id, v] of ctx.vehicles) {
      if (!seen.has(id)) {
        ctx.scene.remove(v.group, v.trail, v.ghost, v.link);
        ctx.vehicles.delete(id);
      }
    }
  }, [snap, rows, replay, selected, showTruth, assetById]);

  return (
    <div className="stage">
      <canvas ref={canvasRef} aria-label="3D 운용도" />
      <div className="fx" />
      <div className="labels">
        <div
          className="vcard station"
          ref={(el) => {
            stationRef.current = el;
          }}
          style={{'--c': 'var(--accent)'} as CSSProperties}>
          <b>STATION</b>
        </div>
        {rows.map((r) => {
          const a = assetById.get(r.id);
          const f = freshnessInfo(r.freshness);
          const color = colors.get(r.id) ?? '#9fe9ff';
          return (
            <button
              key={r.id}
              className="vcard"
              data-s={f.tone}
              data-sel={r.id === selected}
              style={{'--c': color} as CSSProperties}
              ref={(el) => {
                if (el) cardRefs.current.set(r.id, el);
                else cardRefs.current.delete(r.id);
              }}
              onClick={() => onSelect(r.id)}>
              <b>
                {r.id}
                <small>{r.est ? `${(-r.est.u).toFixed(0)}m` : '—'}</small>
              </b>
              <span className="cs">{f.label}</span>
              <span className="cb">
                <i style={{width: `${Math.max(0, Math.min(100, (replay ? null : a?.battery_pct) ?? 0))}%`, display: 'block'}} />
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
