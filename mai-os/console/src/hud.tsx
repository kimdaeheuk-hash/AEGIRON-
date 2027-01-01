// HUD panels. Pure presentation: every number comes from the API snapshot.

import {useState} from 'react';
import type {CSSProperties, ReactNode} from 'react';
import type {AssetRow, EventRow, OrderType, ProposalRow, Role, Seabed, Snapshot, TaskRow, TaskStatus} from './api';
import {PROJECT} from './project';
import {PROPOSAL, ROLE_LABEL, TASK, eventText, fmtT, freshnessInfo} from './labels';

const tint = (c: string) => ({'--c': c}) as CSSProperties;
const num = (v: number | null | undefined, d = 0) => (v === null || v === undefined ? '—' : v.toFixed(d));

export function Gauge({value, label, text}: {value: number; label: string; text: string}) {
  const pct = Math.max(0, Math.min(1, value)) * 100;
  return (
    <div className="gauge">
      <svg viewBox="0 0 40 40" aria-hidden="true">
        <circle className="trk" cx="20" cy="20" r="16" />
        <circle className="val" cx="20" cy="20" r="16" pathLength="100" strokeDasharray={`${pct} 100`} />
      </svg>
      <div>
        <small>{label}</small>
        <div className="v">{text}</div>
      </div>
    </div>
  );
}

function BrandMark() {
  return (
    <svg viewBox="0 0 32 32" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
      <path d="M16 2 28 9v14L16 30 4 23V9z" />
      <path className="wv" d="M8 17c2.7-3 5.3-3 8 0s5.3 3 8 0" />
      <path d="M16 8v5" opacity=".6" />
    </svg>
  );
}

export function TopBar(props: {
  snap: Snapshot | null;
  connected: boolean;
  replaySeq: number | null;
  replayT: number | null;
  role: Role;
  onRole: (r: Role) => void;
}) {
  const {snap, connected, replaySeq, replayT, role, onRole} = props;
  const units = snap?.assets ?? [];
  const live = units.filter((a) => a.freshness === 'LIVE').length;
  const tasks = snap?.tasks ?? [];
  const done = tasks.filter((t) => t.status === 'DONE').length;
  const open = snap?.proposals.filter((p) => p.status === 'OPEN').length ?? 0;
  const lost = units.filter((a) => a.freshness === 'LOST_SUSPECT').length;

  let mode: {text: string; tone: string};
  if (!connected) mode = {text: 'OFFLINE', tone: 'bad'};
  else if (replaySeq !== null) mode = {text: `REPLAY #${replaySeq}`, tone: 'warn'};
  else if (snap?.paused) mode = {text: 'PAUSED', tone: 'dim'};
  else mode = {text: snap?.mode === 'live' ? 'LIVE LINK' : `LIVE ×${snap?.speed ?? 1}`, tone: 'ok'};

  return (
    <header className="hud bar">
      <div className="brand">
        <BrandMark />
        <div>
          <b>{PROJECT.name}</b>
          <small>
            {PROJECT.description}
            {snap ? ` · ${snap.scenario}` : ''}
          </small>
        </div>
      </div>
      <span className="live" data-s={mode.tone}>
        <i />
        {mode.text}
      </span>
      <div className="tele">
        <div className="clock">
          <small>MISSION CLOCK</small>
          <div className="v">{snap ? fmtT(replayT ?? snap.t) : 'T+--:--:--'}</div>
        </div>
        <Gauge value={units.length ? live / units.length : 0} label="UNITS LIVE" text={`${live}/${units.length}`} />
        <Gauge value={tasks.length ? done / tasks.length : 0} label="LANES DONE" text={`${done}/${tasks.length}`} />
        <div className={`kpi ${open ? 'warn' : ''} ${lost ? 'bad' : ''}`}>
          <small>승인 대기</small>
          <div className="v">{open}</div>
        </div>
        <div className="seg" role="group" aria-label="권한">
          {(Object.keys(ROLE_LABEL) as Role[]).map((r) => (
            <button key={r} aria-pressed={role === r} onClick={() => onRole(r)}>
              {ROLE_LABEL[r]}
            </button>
          ))}
        </div>
        <span className="chip" data-s={connected ? 'ok' : 'bad'} style={{marginLeft: 0}}>
          {connected ? '연결됨' : '연결 끊김'}
        </span>
      </div>
    </header>
  );
}

function Uncertainty({r95}: {r95: number | null | undefined}) {
  const REF = 50; // metres across the drawn radius
  const r = r95 == null ? 0 : Math.min(r95, REF) / REF;
  return (
    <div className="unc">
      <svg viewBox="-60 -60 120 120" preserveAspectRatio="xMidYMid slice" role="img" aria-label="위치 불확실성">
        {[1, 0.5, 0.2].map((k) => (
          <circle key={k} r={50 * k} fill="none" stroke="var(--accent)" strokeOpacity=".22" strokeDasharray="2 3" />
        ))}
        <path d="M-60 0H60M0-60V60" stroke="var(--accent)" strokeOpacity=".18" />
        <circle r={Math.max(50 * r, 1.5)} fill="var(--c)" fillOpacity=".18" stroke="var(--c)" strokeWidth="1.2" />
        <circle r="1.8" fill="var(--c)" />
      </svg>
      <span className="ftag">POSITION 95% · ±{num(r95, 1)} m</span>
    </div>
  );
}

const ORDER: Record<OrderType, string> = {HOLD: '정지', RETURN_HOME: '귀환', RESUME: '재개'};

/** What became of the last order, in one line. `asked` is a request still waiting in the inbox. */
function orderStatus(a: AssetRow, asked: OrderType | null): {text: string; tone: string} | null {
  if (asked === 'RETURN_HOME') return {text: '귀환 요청이 승인함에 있습니다 · 감독자 승인 필요', tone: 'warn'};
  if (asked === 'RESUME') return {text: '재개 요청이 승인함에 있습니다 · 승인하면 출발합니다', tone: 'warn'};
  const o = a.order;
  if (o) {
    const name = ORDER[o.type];
    if (o.delivery === 'QUEUED') return {text: `${name} 명령 대기 중 · 기체가 들리면 바로 전달됩니다`, tone: 'warn'};
    if (o.delivery === 'SENT') return {text: `${name} 명령 전달됨 · 기체의 확인을 기다립니다`, tone: 'warn'};
    if (o.delivery === 'FAILED') return {text: `${name} 명령을 기체가 거부함: ${o.detail}`, tone: 'bad'};
    if (o.delivery === 'EXPIRED') return {text: `${name} 명령 만료: ${o.detail}`, tone: 'bad'};
  }
  if (a.disarmed) return {text: '시동 꺼짐 · 재개나 귀환은 감독자가 승인하면 시동을 걸고 출발', tone: 'warn'};
  if (a.state === 'HOLD') return {text: '정지 중 · 임무 재개를 누르고 승인하면 다시 출발', tone: 'ok'};
  if (a.state === 'HOME') return {text: '귀환 중', tone: 'ok'};
  if (a.state === 'RETURNED') return {text: '귀환 완료 · 출발점에서 대기 중', tone: 'ok'};
  return null;
}

function Orders(props: {asset: AssetRow; proposals: ProposalRow[]; role: Role; busy: string | null; onOrder: (id: string, t: OrderType, depthM?: number) => void}) {
  const {asset: a, proposals, role, busy, onOrder} = props;
  const [depth, setDepth] = useState<string | null>(null); // open while the operator sets the depth
  if (a.kind === 'BUOY') return null; // moored
  const isOpen = (type: OrderType) =>
    proposals.some((p) => p.status === 'OPEN' && p.commands?.some((c) => c.target === a.asset_id && c.type === type));
  const returnAsked = isOpen('RETURN_HOME');
  const resumeAsked = isOpen('RESUME');
  const isSub = a.kind === 'AUV' || a.kind === 'ROV';
  const st = orderStatus(a, returnAsked ? 'RETURN_HOME' : resumeAsked ? 'RESUME' : null);
  const off = (type: OrderType) => role === 'viewer' || busy === `${type}:${a.asset_id}`;
  return (
    <div className="orders">
      <button className="stop" disabled={off('HOLD')} onClick={() => onOrder(a.asset_id, 'HOLD')}>
        {a.asset_id} 정지
      </button>
      <button disabled={off('RESUME') || !a.stopped || resumeAsked} onClick={() => onOrder(a.asset_id, 'RESUME')}>
        임무 재개
      </button>
      <button
        disabled={off('RETURN_HOME') || returnAsked}
        aria-expanded={isSub ? depth !== null : undefined}
        onClick={() => {
          if (!isSub) onOrder(a.asset_id, 'RETURN_HOME');
          else setDepth(depth === null ? String(a.return_depth_m ?? '') : null);
        }}
      >
        귀환
      </button>
      {depth !== null && !returnAsked ? (
        <form
          className="depth"
          onSubmit={(e) => {
            e.preventDefault();
            onOrder(a.asset_id, 'RETURN_HOME', Number(depth));
            setDepth(null);
          }}
        >
          <label>
            귀환 수심
            <input type="number" min="0" max="1000" step="0.5" required autoFocus value={depth} onChange={(e) => setDepth(e.target.value)} />m
          </label>
          <button className="pri" disabled={off('RETURN_HOME')}>
            귀환 요청
          </button>
          <small>지나는 배의 밑바닥보다 깊고 해저보다 얕게. 이 수심으로 맞춘 뒤 출발점까지 갑니다.</small>
        </form>
      ) : null}
      {st ? (
        <p role="status" data-s={st.tone}>
          {st.text}
        </p>
      ) : null}
    </div>
  );
}

export function AssetPanel(props: {
  asset: AssetRow | null;
  proposals: ProposalRow[];
  orderBusy: string | null;
  orderError: string | null;
  onOrder: (id: string, t: OrderType, depthM?: number) => void;
  color: string;
  role: Role;
  busy: boolean;
  notice: string | null;
  onReassign: (id: string) => void;
}) {
  const {asset: a, color, role, busy, notice, onReassign} = props;
  if (!a) {
    return (
      <aside className="hud assetp" aria-label="기체 상세">
        <div className="ph">
          <span className="tag">UNIT</span>
          <h2>기체를 선택하세요</h2>
        </div>
        <p className="hint" style={{padding: '0 16px'}}>
          3D 화면의 기체 카드나 오른쪽 목록을 누르면 상세가 보입니다.
        </p>
      </aside>
    );
  }
  const f = freshnessInfo(a.freshness);
  const batt = a.battery_pct ?? null;
  const cells = batt === null ? 0 : Math.round(batt / 10);
  return (
    <aside className="hud assetp" style={tint(color)} aria-label="기체 상세">
      <div className="ph">
        <span className="tag">UNIT</span>
        <h2>{a.asset_id}</h2>
        <span className="chip" data-s={f.tone}>
          {f.label}
        </span>
      </div>
      <div className="a-sub">
        <span>{a.kind}</span>
        <span className="mono">{a.age_s == null ? '수신 없음' : `최종 수신 ${a.age_s.toFixed(0)}s 전`}</span>
      </div>
      <Orders key={a.asset_id} asset={a} proposals={props.proposals} role={role} busy={props.orderBusy} onOrder={props.onOrder} />
      {props.orderError ? (
        <p className="err" role="alert">
          {props.orderError}
        </p>
      ) : null}
      <dl className="kv">
        <div>
          <dt>DEPTH</dt>
          <dd>
            {num(a.depth_m, 1)} <small>m</small>
          </dd>
        </div>
        <div>
          <dt>SPEED</dt>
          <dd>
            {num(a.speed_mps, 1)} <small>m/s</small>
          </dd>
        </div>
        <div>
          <dt>HEADING</dt>
          <dd>
            {num(a.heading_deg, 0)} <small>°</small>
          </dd>
        </div>
        <div>
          <dt>WATER TEMP</dt>
          <dd>
            {num(a.water_temp_c, 1)} <small>°C</small>
          </dd>
        </div>
        <div className="wide">
          <dt>BATTERY</dt>
          <dd>
            {num(batt, 0)} <small>%</small>
          </dd>
          <div className="bat" aria-hidden="true">
            {Array.from({length: 10}, (_, i) => (
              <i key={i} className={i < cells ? 'on' : ''} />
            ))}
          </div>
        </div>
        <div className="wide">
          <dt>MISSION</dt>
          <dd>
            {a.task_id || '—'} <small>· {a.state ?? '—'}</small>
          </dd>
        </div>
        <div className="wide">
          <dt>EST. POSITION E / N</dt>
          <dd className="mono">{a.est ? `${a.est.e.toFixed(0)} / ${a.est.n.toFixed(0)} m` : '—'}</dd>
        </div>
      </dl>
      <Uncertainty r95={a.est?.r95} />
      <div className="act">
        {notice ? <p className="hint">{notice}</p> : null}
        <button className="danger" disabled={role === 'viewer' || busy} onClick={() => onReassign(a.asset_id)}>
          남은 측선 재배정 제안
        </button>
        <p className="hint">제안만 만듭니다. 승인함에서 승인하기 전에는 아무 명령도 나가지 않습니다.</p>
      </div>
    </aside>
  );
}

function commandSummary(p: ProposalRow): string {
  const by = new Map<string, number>();
  for (const c of p.commands ?? []) by.set(`${c.target} ${c.type}`, (by.get(`${c.target} ${c.type}`) ?? 0) + 1);
  return [...by].map(([k, n]) => `${k} ×${n}`).join(' · ');
}

const isOrder = (type: string) => type in ORDER;

/** Stop, return and resume orders that did not work: shown whichever unit is selected. */
function orderProblems(assets: AssetRow[]): string[] {
  return assets
    .filter((a) => a.order?.delivery === 'FAILED' || a.order?.delivery === 'EXPIRED')
    .map((a) => `${a.asset_id} ${orderStatus(a, null)?.text}`);
}

/** Commands of the latest approved plan that never took effect, one line per vehicle. */
function commandProblems(proposals: ProposalRow[]): string[] {
  const last = proposals.filter((p) => p.status === 'APPROVED' && !p.commands?.every((c) => isOrder(c.type))).at(-1);
  const by = new Map<string, number>();
  for (const c of last?.commands ?? []) {
    if (c.delivery !== 'FAILED' && c.delivery !== 'EXPIRED') continue;
    const k = `${c.target} 명령 ${c.delivery === 'FAILED' ? '거부' : '만료'}: ${c.detail || '이유 없음'}`;
    by.set(k, (by.get(k) ?? 0) + 1);
  }
  return [...by].map(([k, n]) => (n > 1 ? `${k} (${n}건)` : k));
}

function SignalBars({tone, bars}: {tone: string; bars: number}) {
  return (
    <span className="sig" data-s={tone} aria-hidden="true">
      {[0, 1, 2, 3].map((i) => (
        <i key={i} className={i < bars ? 'on' : ''} />
      ))}
    </span>
  );
}

export function RosterPanel(props: {
  snap: Snapshot | null;
  colors: Map<string, string>;
  selected: string | null;
  onSelect: (id: string) => void;
  role: Role;
  busy: string | null;
  error: string | null;
  onRepropose: () => void;
  onDecide: (id: string, decision: 'APPROVE' | 'REJECT') => void;
}) {
  const {snap, colors, selected, onSelect, role, busy, error, onRepropose, onDecide} = props;
  const proposals = snap?.proposals ?? [];
  const open = proposals.filter((p) => p.status === 'OPEN');
  const closed = proposals.filter((p) => p.status !== 'OPEN').slice(-3).reverse();
  const problems = [...orderProblems(snap?.assets ?? []), ...commandProblems(proposals)];
  // lanes nobody was given: the plan was rejected or timed out
  const unplanned = open.length === 0 && (snap?.tasks ?? []).some((t) => t.status === 'PLANNED');
  const canAct = role !== 'viewer';
  const mayDecide = (p: ProposalRow) => (p.risk_level === 'L3' ? role === 'supervisor' : canAct);
  const events: EventRow[] = snap?.events ?? [];

  return (
    <aside className="hud rosterp" aria-label="승인함과 기체 목록">
      <div className="ph">
        <span className="tag">INBOX</span>
        <h2>승인함</h2>
        <span className="r">{open.length ? `${open.length}건 대기` : '대기 없음'}</span>
      </div>
      <div className="scrollcol">
        {error ? <p className="err">{error}</p> : null}
        <div className="inbox">
          {open.length === 0 ? <p className="empty">승인 대기 중인 제안이 없습니다</p> : null}
          {unplanned ? (
            <button className="pri" disabled={!canAct || busy === 'plan'} onClick={onRepropose}>
              배정 안 된 측선 다시 제안
            </button>
          ) : null}
          {open.map((p) => (
            <article className="prop" key={p.proposal_id}>
              <h3>{p.reason}</h3>
              <p>
                {p.risk_level} · {commandSummary(p) || '명령 없음'}
                {p.risk_level === 'L3' ? ' · 감독자만 결정' : ''}
                {p.created_t != null ? ` · 제안 ${fmtT(p.created_t)}` : ''}
              </p>
              {p.warnings?.length ? (
                <ul className="warns" aria-label="경로 경고">
                  {p.warnings.map((w) => (
                    <li key={w}>{w}</li>
                  ))}
                </ul>
              ) : null}
              <div className="btns">
                <button
                  className="pri"
                  disabled={!mayDecide(p) || busy === p.proposal_id}
                  onClick={() => onDecide(p.proposal_id, 'APPROVE')}>
                  승인
                </button>
                <button disabled={!mayDecide(p) || busy === p.proposal_id} onClick={() => onDecide(p.proposal_id, 'REJECT')}>
                  반려
                </button>
              </div>
            </article>
          ))}
        </div>
        {problems.length ? (
          <div role="status">
            {problems.map((c) => (
              <p className="err" key={c}>
                {c}
              </p>
            ))}
          </div>
        ) : null}
        {closed.length ? (
          <>
            <div className="sec">
              <span>PROCESSED</span>
            </div>
            <ul className="done-list">
              {closed.map((p) => (
                <li key={p.proposal_id}>
                  <span>{p.reason}</span>
                  <span>{PROPOSAL[p.status]}</span>
                </li>
              ))}
            </ul>
          </>
        ) : null}

        <div className="sec">
          <span>UNITS</span>
          <span>{snap?.assets.length ?? 0}</span>
        </div>
        <div className="fleet">
          {(snap?.assets ?? []).map((a) => {
            const f = freshnessInfo(a.freshness);
            return (
              <button
                key={a.asset_id}
                className="unit"
                style={tint(colors.get(a.asset_id) ?? '#9fe9ff')}
                aria-pressed={a.asset_id === selected}
                onClick={() => onSelect(a.asset_id)}>
                <span className="u-tag">{a.asset_id}</span>
                <SignalBars tone={f.tone} bars={f.bars} />
                <span className="u-st" data-s={f.tone}>
                  {f.label}
                </span>
                <span className="u-bar">
                  <i style={{width: `${Math.max(0, Math.min(100, a.battery_pct ?? 0))}%`}} />
                </span>
              </button>
            );
          })}
        </div>

        <div className="sec">
          <span>EVENT FEED</span>
        </div>
        <ul className="feed">
          {events.length === 0 ? <li style={{display: 'block', color: 'var(--soft)'}}>아직 이벤트가 없습니다</li> : null}
          {events.slice(0, 14).map((e) => {
            const t = eventText(e.type, e.detail);
            return (
              <li key={e.seq} data-s={t.tone}>
                <time>{fmtT(e.t).slice(2)}</time>
                <span>
                  {e.asset_id ? `${e.asset_id} · ` : ''}
                  {t.text}
                </span>
              </li>
            );
          })}
        </ul>
      </div>
    </aside>
  );
}

const SPEEDS = [1, 10, 30, 100];

const COARSE_M = 100; // a grid this wide can hide a rock, a wreck or a breakwater

function ChartTag({source: s}: {source: Seabed['source'] | undefined}) {
  if (!s || s.kind === 'sim') return null;
  if (s.kind === 'flat')
    return (
      <span className="chip" data-s="warn" title="해도 파일이 없어 어디나 이 수심이라고 보고 검사합니다">
        해도 없음 · {num(s.assumed_m)} m로 가정
      </span>
    );
  const coarse = (s.cell_m ?? 0) > COARSE_M;
  const part = (s.known_pct ?? 100) < 100;
  return (
    <span
      className="chip"
      data-s={coarse ? 'warn' : 'ok'}
      title={`${s.name} · 화면 범위의 ${s.known_pct}%에 수심이 있습니다. 없는 곳은 ${num(s.assumed_m)} m로 가정합니다`}>
      해도 · 격자 {num(s.cell_m)} m{coarse ? ' · 거침' : ''}
      {part ? ` · ${s.known_pct}%` : ''}
    </span>
  );
}

export function PlanPanel(props: {
  chart: Seabed['source'] | undefined;
  tasks: {task_id: string; assignee: string | null; status: TaskStatus}[];
  colors: Map<string, string>;
  selected: string | null;
  onSelect: (id: string) => void;
  snap: Snapshot | null;
  canControl: boolean;
  onControl: (b: {speed?: number; paused?: boolean}) => void;
  replaySeq: number | null;
  onReplay: (seq: number | null) => void;
  showTruth: boolean;
  onTruth: (v: boolean) => void;
}) {
  const {chart, tasks, colors, selected, onSelect, snap, canControl, onControl, replaySeq, onReplay, showTruth, onTruth} = props;
  const max = Math.max(snap?.seq ?? 1, 1);
  const rows = new Map<string, TaskRow[]>();
  for (const t of [...tasks].sort((x, y) => x.task_id.localeCompare(y.task_id))) {
    const k = t.assignee ?? '';
    rows.set(k, [...(rows.get(k) ?? []), t as TaskRow]);
  }
  const keys = [...rows.keys()].sort((a, b) => (a === '' ? 1 : b === '' ? -1 : a.localeCompare(b)));

  return (
    <section className="hud planp" aria-label="임무 계획">
      <div className="plan-head">
        <span className="tag">MISSION PLAN</span>
        <h2>측선 {tasks.length}개</h2>
        <ChartTag source={chart} />
        <div className="replay">
          <span>기록</span>
          <input
            type="range"
            aria-label="기록 되감기"
            min={1}
            max={max}
            step={1}
            value={Math.min(replaySeq ?? max, max)}
            disabled={!snap}
            onChange={(e) => {
              const v = Number(e.target.value);
              onReplay(v >= max ? null : v);
            }}
          />
          <output>#{replaySeq ?? max}</output>
          <button disabled={replaySeq === null} onClick={() => onReplay(null)}>
            LIVE
          </button>
        </div>
        <div className="ctl">
          {snap?.mode === 'live' ? (
            <span className="hint">실제 기체 연결 · 배속과 시뮬레이터 위치는 없습니다</span>
          ) : (
            <>
              <label className="tog">
                <input type="checkbox" checked={showTruth} onChange={(e) => onTruth(e.target.checked)} />
                시뮬레이터 실제 위치
              </label>
              <div className="seg" role="group" aria-label="시뮬레이션 배속">
                {SPEEDS.map((s) => (
                  <button
                    key={s}
                    aria-pressed={snap?.speed === s}
                    disabled={!canControl || !snap}
                    onClick={() => onControl({speed: s})}>
                    ×{s}
                  </button>
                ))}
              </div>
              <button className="pri" disabled={!canControl || !snap} onClick={() => onControl({paused: !snap?.paused})}>
                {snap?.paused ? '재개' : '일시정지'}
              </button>
            </>
          )}
        </div>
      </div>
      <div className="plan-body">
        {keys.map((k) => {
          const list = rows.get(k) ?? [];
          const done = list.filter((t) => t.status === 'DONE').length;
          const row: ReactNode = (
            <div
              className="prow"
              key={k || 'none'}
              data-on={k !== '' && k === selected}
              style={tint(colors.get(k) ?? '#ffb547')}
              onClick={() => k && onSelect(k)}>
              <span className="pl">{k || '미배정'}</span>
              <div className="lanes">
                {list.map((t) => (
                  <span className="ln" key={t.task_id} data-st={t.status} title={`${t.task_id} · ${TASK[t.status]}`}>
                    {t.task_id}
                  </span>
                ))}
              </div>
              <span className="pn">
                {done}/{list.length}
              </span>
            </div>
          );
          return row;
        })}
        {keys.length === 0 ? <p className="hint">측선이 없습니다</p> : null}
      </div>
    </section>
  );
}
