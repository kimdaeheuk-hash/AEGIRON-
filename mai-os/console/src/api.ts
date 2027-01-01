// Types and helpers for the MAI-OS API (see maios/api/app.py and maios/runtime.py).

import {useCallback, useEffect, useRef, useState} from 'react';

export type Role = 'viewer' | 'operator' | 'supervisor';
export type Freshness = 'LIVE' | 'STALE' | 'OUT_OF_RANGE' | 'LOST_SUSPECT' | null;
export type TaskStatus = 'PLANNED' | 'ASSIGNED' | 'ACTIVE' | 'DONE' | 'ORPHANED';
export type ProposalStatus = 'OPEN' | 'APPROVED' | 'REJECTED' | 'EXPIRED';

/** Local demo accounts (the server's default MAIOS_USERS). Real deployments set their own. */
export const DEMO_TOKENS: Record<Role, string> = {
  viewer: 'demo-viewer',
  operator: 'demo-operator',
  supervisor: 'demo-supervisor',
};

export type OrderType = 'HOLD' | 'RETURN_HOME' | 'RESUME';

export interface Estimate {
  e: number;
  n: number;
  u: number;
  r95: number;
}

export type AssetRow = {
  asset_id: string;
  kind: string;
  freshness: Freshness;
  age_s: number | null;
  est: Estimate | null;
  battery_pct?: number | null;
  speed_mps?: number | null;
  heading_deg?: number | null;
  depth_m?: number | null;
  state?: string;
  task_id?: string;
  wp_index?: number;
  water_temp_c?: number | null;
  /** An operator's stop stands, or the vehicle says that it holds. */
  stopped?: boolean;
  /** The vehicle says that its motors are off: a resume or return must arm it. */
  disarmed?: boolean;
  /** Depth at which this AUV or ROV comes home unless the operator says otherwise. */
  return_depth_m?: number | null;
  /** The latest stop, return or resume order released to this vehicle. */
  order?: {type: OrderType; delivery: string; detail: string} | null;
};

export type TaskRow = {
  task_id: string;
  assignee: string | null;
  status: TaskStatus;
  lane?: number[][];
};

export type CommandRow = {
  target: string;
  type: string;
  task_id: string | null;
  delivery: string;
  detail?: string;
};

export type ProposalRow = {
  proposal_id: string;
  reason: string;
  risk_level: string;
  status: ProposalStatus;
  created_t?: number | null;
  /** What the chart says about the routes this orders: land, shallows, uncharted water. */
  warnings?: string[];
  commands?: CommandRow[];
};

export type EventRow = {
  seq: number;
  t: number;
  type: string;
  actor: string;
  asset_id?: string | null;
  detail?: string | null;
};

export interface Snapshot {
  t: number;
  seq: number;
  speed: number;
  paused: boolean;
  scenario: string;
  mode: 'sim' | 'live';
  store_error?: string | null;
  area: {e_min: number; e_max: number; n_min: number; n_max: number};
  coverage: {station_e: number; station_n: number; range_m: Record<string, number>};
  assets: AssetRow[];
  tasks: TaskRow[];
  proposals: ProposalRow[];
  events: EventRow[];
  sim_truth?: Record<string, {e: number; n: number; u: number; failed: boolean}>;
}

/** What /api/replay returns: the stored view at one event seq. */
export interface ReplayView {
  t: number;
  seq: number;
  assets: {asset_id: string; freshness: Freshness; est: Estimate; est_t: number}[];
  tasks: {task_id: string; assignee: string | null; status: TaskStatus}[];
  proposals: {proposal_id: string; reason: string; risk_level: string; status: ProposalStatus}[];
  lost: Record<string, unknown>;
}

export interface Seabed {
  e0: number;
  n0: number;
  step: number;
  ne: number;
  nn: number;
  /** null = not on the chart */
  depth_m: (number | null)[][];
  source: {
    kind: 'sim' | 'flat' | 'chart';
    /** The depth taken for granted where nothing is charted. */
    assumed_m?: number;
    name?: string;
    cell_m?: number;
    known_pct?: number;
  };
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function api<T>(
  token: string,
  path: string,
  init?: {method?: string; body?: unknown},
): Promise<T> {
  const res = await fetch(path, {
    method: init?.method ?? 'GET',
    headers: {
      Authorization: `Bearer ${token}`,
      ...(init?.body === undefined ? {} : {'Content-Type': 'application/json'}),
    },
    body: init?.body === undefined ? undefined : JSON.stringify(init.body),
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = (await res.json()) as {detail?: unknown};
      if (typeof j.detail === 'string') detail = j.detail;
    } catch {
      /* keep statusText */
    }
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

/** Live snapshot stream with automatic reconnect. */
export function useLive(token: string, truth: boolean) {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    let closed = false;
    let ws: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const open = () => {
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      ws = new WebSocket(
        `${proto}://${location.host}/ws?token=${encodeURIComponent(token)}${truth ? '&truth=true' : ''}`,
      );
      // a socket being replaced (role change) closes late: it must not mark the new one offline
      ws.onopen = () => !closed && setConnected(true);
      ws.onmessage = (m) => !closed && setSnap(JSON.parse(m.data as string) as Snapshot);
      ws.onclose = () => {
        if (closed) return;
        setConnected(false);
        timer = setTimeout(open, 1000);
      };
    };
    open();
    return () => {
      closed = true;
      clearTimeout(timer);
      ws?.close();
    };
  }, [token, truth]);

  return {snap, connected};
}

/** Fetch the replay view for a seq, ignoring answers that arrive out of order. */
export function useReplay(token: string, seq: number | null) {
  const [view, setView] = useState<ReplayView | null>(null);
  const latest = useRef(0);

  const load = useCallback(
    async (s: number) => {
      const id = ++latest.current;
      const v = await api<ReplayView>(token, `/api/replay?until_seq=${s}`);
      if (id === latest.current) setView(v);
    },
    [token],
  );

  useEffect(() => {
    if (seq === null) {
      latest.current++; // drop any answer still in flight
      return;
    }
    const h = setTimeout(() => load(seq).catch(() => undefined), 120);
    return () => clearTimeout(h);
  }, [seq, load]);

  return seq === null ? null : view;
}
