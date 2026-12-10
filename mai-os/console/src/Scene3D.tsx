// 3D operating picture: seabed, comms coverage, survey lanes and each vehicle with its
// position-uncertainty radius. Everything is drawn from the API's data; the scene keeps
// no state of its own except trails.

import {useEffect, useRef} from 'react';
import * as THREE from 'three';
import {OrbitControls} from 'three/examples/jsm/controls/OrbitControls.js';
import type {AssetRow, Freshness, ReplayView, Seabed, Snapshot, TaskStatus} from './api';

const S = 0.1; // scene units per metre
const VEX = 2.5; // vertical exaggeration
const LANE_ALTITUDE_M = 12;

const FRESH_COLOR: Record<string, number> = {
  LIVE: 0x3dffb0,
  STALE: 0xffc24a,
  OUT_OF_RANGE: 0x6fa8ff,
  LOST_SUSPECT: 0xff4d5e,
};
const NO_FIX = 0x8899aa;
const LANE_COLOR: Record<TaskStatus, number> = {
  PLANNED: 0x4a5b78,
  ASSIGNED: 0x4f7dff,
  ACTIVE: 0x2ee6ff,
  DONE: 0x2fe38a,
  ORPHANED: 0xffb020,
};

const freshnessColor = (f: Freshness) => (f ? (FRESH_COLOR[f] ?? NO_FIX) : NO_FIX);

const toScene = (e: number, n: number, u: number) => new THREE.Vector3(e * S, u * S * VEX, -n * S);

function depthAt(sb: Seabed, e: number, n: number): number {
  const fi = Math.min(Math.max((e - sb.e0) / sb.step, 0), sb.ne - 1.001);
  const fj = Math.min(Math.max((n - sb.n0) / sb.step, 0), sb.nn - 1.001);
  const i = Math.floor(fi);
  const j = Math.floor(fj);
  const a = fi - i;
  const b = fj - j;
  const d = sb.depth_m;
  return (
    d[j][i] * (1 - a) * (1 - b) +
    d[j][i + 1] * a * (1 - b) +
    d[j + 1][i] * (1 - a) * b +
    d[j + 1][i + 1] * a * b
  );
}

function makeLabel(text: string): THREE.Sprite {
  const c = document.createElement('canvas');
  c.width = 256;
  c.height = 64;
  const g = c.getContext('2d');
  if (g) {
    g.font = '600 34px ui-monospace, Menlo, monospace';
    g.textAlign = 'center';
    g.textBaseline = 'middle';
    g.fillStyle = '#e8f4ff';
    g.shadowColor = '#000';
    g.shadowBlur = 8;
    g.fillText(text, 128, 32);
  }
  const tex = new THREE.CanvasTexture(c);
  const sp = new THREE.Sprite(new THREE.SpriteMaterial({map: tex, depthTest: false, transparent: true}));
  sp.scale.set(10, 2.5, 1);
  sp.renderOrder = 10;
  return sp;
}

interface VehicleObj {
  group: THREE.Group;
  body: THREE.Mesh;
  halo: THREE.Mesh;
  ring: THREE.LineLoop;
  select: THREE.LineLoop;
  trail: THREE.Line;
  trailPts: THREE.Vector3[];
  ghost: THREE.Mesh;
}

interface Ctx {
  renderer: THREE.WebGLRenderer;
  scene: THREE.Scene;
  camera: THREE.PerspectiveCamera;
  controls: OrbitControls;
  world: THREE.Group; // seabed + static overlays, rebuilt when the scenario changes
  lanes: THREE.Group;
  vehicles: Map<string, VehicleObj>;
  raycaster: THREE.Raycaster;
  frame: number;
  laneSig: string;
  worldSig: string;
}

function circlePoints(r: number, n = 72): THREE.Vector3[] {
  return Array.from({length: n}, (_, k) => {
    const a = (k / n) * Math.PI * 2;
    return new THREE.Vector3(Math.cos(a) * r, 0, Math.sin(a) * r);
  });
}

function makeVehicle(a: AssetRow, ctx: Ctx): VehicleObj {
  const group = new THREE.Group();
  let geo: THREE.BufferGeometry;
  if (a.kind === 'BUOY') geo = new THREE.SphereGeometry(0.9, 16, 12);
  else if (a.kind === 'USV') geo = new THREE.BoxGeometry(1.6, 0.7, 3.4);
  else {
    geo = new THREE.ConeGeometry(0.9, 3.6, 10);
    geo.rotateX(-Math.PI / 2); // tip toward -z (north)
  }
  const body = new THREE.Mesh(geo, new THREE.MeshBasicMaterial({color: NO_FIX}));
  body.userData.assetId = a.asset_id;
  group.add(body);

  const halo = new THREE.Mesh(
    new THREE.CircleGeometry(1, 48).rotateX(-Math.PI / 2),
    new THREE.MeshBasicMaterial({color: NO_FIX, transparent: true, opacity: 0.12, depthWrite: false}),
  );
  const ring = new THREE.LineLoop(
    new THREE.BufferGeometry().setFromPoints(circlePoints(1)),
    new THREE.LineBasicMaterial({color: NO_FIX, transparent: true, opacity: 0.8}),
  );
  const select = new THREE.LineLoop(
    new THREE.BufferGeometry().setFromPoints(circlePoints(3.2)),
    new THREE.LineBasicMaterial({color: 0xffffff}),
  );
  select.visible = false;
  const label = makeLabel(a.asset_id);
  label.position.set(0, 3.2, 0);
  group.add(halo, ring, select, label);

  const trail = new THREE.Line(
    new THREE.BufferGeometry(),
    new THREE.LineBasicMaterial({color: NO_FIX, transparent: true, opacity: 0.45}),
  );
  const ghost = new THREE.Mesh(
    new THREE.SphereGeometry(0.9, 10, 8),
    new THREE.MeshBasicMaterial({color: 0xffffff, wireframe: true, transparent: true, opacity: 0.6}),
  );
  ghost.visible = false;
  ctx.scene.add(group, trail, ghost);
  return {group, body, halo, ring, select, trail, trailPts: [], ghost};
}

function buildWorld(ctx: Ctx, snap: Snapshot, sb: Seabed) {
  ctx.world.clear();
  // seabed: coloured by depth, with a faint wireframe on top
  const pos: number[] = [];
  const col: number[] = [];
  const shallow = new THREE.Color(0x1f8f96);
  const deep = new THREE.Color(0x07203f);
  const flat = sb.depth_m.flat();
  const dMin = Math.min(...flat);
  const dMax = Math.max(...flat);
  for (let j = 0; j < sb.nn; j++) {
    for (let i = 0; i < sb.ne; i++) {
      const d = sb.depth_m[j][i];
      const v = toScene(sb.e0 + i * sb.step, sb.n0 + j * sb.step, -d);
      pos.push(v.x, v.y, v.z);
      const c = shallow.clone().lerp(deep, (d - dMin) / (dMax - dMin || 1));
      col.push(c.r, c.g, c.b);
    }
  }
  const idx: number[] = [];
  for (let j = 0; j < sb.nn - 1; j++) {
    for (let i = 0; i < sb.ne - 1; i++) {
      const a = j * sb.ne + i;
      idx.push(a, a + 1, a + sb.ne, a + 1, a + sb.ne + 1, a + sb.ne);
    }
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('color', new THREE.Float32BufferAttribute(col, 3));
  g.setIndex(idx);
  g.computeVertexNormals();
  const mesh = new THREE.Mesh(
    g,
    new THREE.MeshLambertMaterial({vertexColors: true, side: THREE.DoubleSide}),
  );
  const wire = new THREE.LineSegments(
    new THREE.WireframeGeometry(g),
    new THREE.LineBasicMaterial({color: 0x4bd8ff, transparent: true, opacity: 0.1}),
  );
  ctx.world.add(mesh, wire);

  // sea surface grid
  const w = (sb.ne - 1) * sb.step * S;
  const h = (sb.nn - 1) * sb.step * S;
  const grid = new THREE.GridHelper(Math.max(w, h), 24, 0x2a6a8a, 0x15405a);
  (grid.material as THREE.Material).transparent = true;
  (grid.material as THREE.Material).opacity = 0.35;
  grid.position.set((sb.e0 * S) + w / 2, 0, -((sb.n0 * S) + h / 2));
  ctx.world.add(grid);

  // survey area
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
      new THREE.LineBasicMaterial({color: 0xffffff, transparent: true, opacity: 0.5}),
    ),
  );

  // acoustic coverage around the station
  const cv = snap.coverage;
  const acoustic = cv.range_m.AUV ?? 800;
  const st = toScene(cv.station_e, cv.station_n, -0.5);
  const ring = new THREE.LineLoop(
    new THREE.BufferGeometry().setFromPoints(circlePoints(acoustic * S)),
    new THREE.LineDashedMaterial({color: 0x2ee6ff, dashSize: 2, gapSize: 1.5, transparent: true, opacity: 0.9}),
  );
  ring.computeLineDistances();
  ring.position.copy(st);
  const disc = new THREE.Mesh(
    new THREE.CircleGeometry(acoustic * S, 72).rotateX(-Math.PI / 2),
    new THREE.MeshBasicMaterial({color: 0x2ee6ff, transparent: true, opacity: 0.04, depthWrite: false}),
  );
  disc.position.copy(st);
  const station = new THREE.Mesh(
    new THREE.OctahedronGeometry(1.4),
    new THREE.MeshBasicMaterial({color: 0xffffff}),
  );
  station.position.copy(st).setY(0.6);
  const stLabel = makeLabel('STATION');
  stLabel.position.copy(st).setY(4);
  ctx.world.add(ring, disc, station, stLabel);
}

function buildLanes(ctx: Ctx, snap: Snapshot, sb: Seabed, status: Map<string, TaskStatus>) {
  ctx.lanes.clear();
  for (const t of snap.tasks) {
    if (!t.lane || t.lane.length < 2) continue;
    const pts: THREE.Vector3[] = [];
    const [a, b] = [t.lane[0], t.lane[t.lane.length - 1]];
    const len = Math.hypot(b[0] - a[0], b[1] - a[1]);
    const n = Math.max(2, Math.ceil(len / 20));
    for (let k = 0; k <= n; k++) {
      const e = a[0] + ((b[0] - a[0]) * k) / n;
      const nn = a[1] + ((b[1] - a[1]) * k) / n;
      pts.push(toScene(e, nn, -(depthAt(sb, e, nn) - LANE_ALTITUDE_M)));
    }
    const st = status.get(t.task_id) ?? t.status;
    ctx.lanes.add(
      new THREE.Line(
        new THREE.BufferGeometry().setFromPoints(pts),
        new THREE.LineBasicMaterial({color: LANE_COLOR[st], transparent: true, opacity: st === 'PLANNED' ? 0.5 : 0.95}),
      ),
    );
  }
}

interface Props {
  snap: Snapshot | null;
  seabed: Seabed | null;
  replay: ReplayView | null;
  showTruth: boolean;
  selected: string | null;
  onSelect: (id: string | null) => void;
}

export default function Scene3D({snap, seabed, replay, showTruth, selected, onSelect}: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const ctxRef = useRef<Ctx | null>(null);
  const selectRef = useRef(onSelect);
  useEffect(() => {
    selectRef.current = onSelect;
  }, [onSelect]);

  // one-time scene setup
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const renderer = new THREE.WebGLRenderer({canvas, antialias: true, alpha: true, preserveDrawingBuffer: true});
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    const scene = new THREE.Scene();
    scene.fog = new THREE.FogExp2(0x060d18, 0.0028);
    const camera = new THREE.PerspectiveCamera(48, 1, 0.5, 2000);
    camera.position.set(0, 135, 95);
    const controls = new OrbitControls(camera, canvas);
    controls.target.set(0, -12, -38);
    controls.enableDamping = true;
    controls.maxPolarAngle = Math.PI * 0.49;
    controls.update();
    const world = new THREE.Group();
    const lanes = new THREE.Group();
    scene.add(world, lanes);
    scene.add(new THREE.AmbientLight(0xffffff, 0.55));
    const sun = new THREE.DirectionalLight(0xbfe8ff, 1.5);
    sun.position.set(-60, 120, 40);
    scene.add(sun);
    const ctx: Ctx = {
      renderer, scene, camera, controls, world, lanes,
      vehicles: new Map(), raycaster: new THREE.Raycaster(), frame: 0, laneSig: '', worldSig: '',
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

    const loop = () => {
      ctx.frame = requestAnimationFrame(loop);
      controls.update();
      renderer.render(scene, camera);
    };
    loop();

    return () => {
      cancelAnimationFrame(ctx.frame);
      ro.disconnect();
      canvas.removeEventListener('pointerdown', onDown);
      canvas.removeEventListener('pointerup', onUp);
      controls.dispose();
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
    ctx.laneSig = '';
  }, [snap, seabed]);

  // lanes follow task status
  const laneLookup = useRef(new Map<string, number[][]>());
  useEffect(() => {
    const ctx = ctxRef.current;
    if (!ctx || !snap || !seabed) return;
    for (const t of snap.tasks) if (t.lane) laneLookup.current.set(t.task_id, t.lane);
    const tasks = replay
      ? replay.tasks.map((t) => ({...t, lane: laneLookup.current.get(t.task_id)}))
      : snap.tasks;
    const sig = tasks.map((t) => `${t.task_id}:${t.status}`).join(',');
    if (sig === ctx.laneSig) return;
    ctx.laneSig = sig;
    buildLanes(ctx, {...snap, tasks}, seabed, new Map(tasks.map((t) => [t.task_id, t.status])));
  }, [snap, seabed, replay]);

  // vehicles
  useEffect(() => {
    const ctx = ctxRef.current;
    if (!ctx || !snap) return;
    const live = new Map(snap.assets.map((a) => [a.asset_id, a]));
    const rows: {id: string; kind: string; freshness: Freshness; est: AssetRow['est']}[] = replay
      ? replay.assets.map((a) => ({id: a.asset_id, kind: live.get(a.asset_id)?.kind ?? 'AUV', freshness: a.freshness, est: a.est}))
      : snap.assets.map((a) => ({id: a.asset_id, kind: a.kind, freshness: a.freshness, est: a.est}));
    const seen = new Set<string>();
    for (const r of rows) {
      seen.add(r.id);
      let v = ctx.vehicles.get(r.id);
      if (!v) {
        v = makeVehicle(live.get(r.id) ?? ({asset_id: r.id, kind: r.kind} as AssetRow), ctx);
        ctx.vehicles.set(r.id, v);
      }
      const color = freshnessColor(r.freshness);
      (v.body.material as THREE.MeshBasicMaterial).color.setHex(color);
      (v.halo.material as THREE.MeshBasicMaterial).color.setHex(color);
      (v.ring.material as THREE.LineBasicMaterial).color.setHex(color);
      (v.trail.material as THREE.LineBasicMaterial).color.setHex(color);
      v.group.visible = r.est !== null;
      v.select.visible = r.id === selected;
      if (!r.est) continue;
      const p = toScene(r.est.e, r.est.n, r.est.u);
      v.group.position.copy(p);
      const rr = Math.max(r.est.r95 * S, 0.4);
      v.halo.scale.set(rr, 1, rr);
      v.ring.scale.set(rr, 1, rr);
      const heading = live.get(r.id)?.heading_deg;
      if (heading != null) v.group.rotation.y = -THREE.MathUtils.degToRad(heading);

      if (replay) {
        v.trailPts = [];
        v.trail.visible = false;
      } else {
        v.trail.visible = true;
        const last = v.trailPts[v.trailPts.length - 1];
        if (!last || last.distanceTo(p) > 0.4) {
          v.trailPts.push(p.clone());
          if (v.trailPts.length > 400) v.trailPts.shift();
          v.trail.geometry.setFromPoints(v.trailPts);
        }
      }
      const truth = snap.sim_truth?.[r.id];
      v.ghost.visible = showTruth && !!truth;
      if (truth) {
        v.ghost.position.copy(toScene(truth.e, truth.n, truth.u));
        (v.ghost.material as THREE.MeshBasicMaterial).color.setHex(truth.failed ? 0xff4d5e : 0xffffff);
      }
    }
    for (const [id, v] of ctx.vehicles) {
      if (!seen.has(id)) {
        ctx.scene.remove(v.group, v.trail, v.ghost);
        ctx.vehicles.delete(id);
      }
    }
  }, [snap, replay, selected, showTruth]);

  return <canvas ref={canvasRef} aria-label="3D 운용도" style={{width: '100%', height: '100%', display: 'block'}} />;
}
