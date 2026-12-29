import type {Freshness, ProposalStatus, TaskStatus} from './api';

/** ok = link alive, warn = degraded, bad = lost, dim = no information */
export type Tone = 'ok' | 'warn' | 'bad' | 'dim';

export const FRESHNESS: Record<string, {label: string; tone: Tone; bars: number}> = {
  LIVE: {label: '정상', tone: 'ok', bars: 4},
  STALE: {label: '지연', tone: 'warn', bars: 2},
  OUT_OF_RANGE: {label: '통신권 밖', tone: 'dim', bars: 0},
  LOST_SUSPECT: {label: '두절 의심', tone: 'bad', bars: 1},
};
export const freshnessInfo = (f: Freshness) =>
  (f && FRESHNESS[f]) || {label: '미수신', tone: 'dim' as Tone, bars: 0};

export const TASK: Record<TaskStatus, string> = {
  PLANNED: '계획',
  ASSIGNED: '배정',
  ACTIVE: '수행 중',
  DONE: '완료',
  ORPHANED: '담당 없음',
};

export const PROPOSAL: Record<ProposalStatus, string> = {
  OPEN: '승인 대기',
  APPROVED: '승인',
  REJECTED: '반려',
  EXPIRED: '만료',
};

export const ROLE_LABEL = {viewer: '열람', operator: '운용자', supervisor: '감독자'} as const;

/** Feed wording. Types not listed show their raw name. */
export const EVENT_LABEL: Record<string, {text: string; tone: Tone}> = {
  ASSET_REGISTERED: {text: '기체 등록', tone: 'dim'},
  FRESHNESS_CHANGED: {text: '통신 상태 변경', tone: 'warn'},
  LOST_SUSPECTED: {text: '두절 의심', tone: 'bad'},
  PROPOSAL_CREATED: {text: '제안 생성', tone: 'warn'},
  PROPOSAL_DECIDED: {text: '제안 처리', tone: 'ok'},
  PROPOSAL_UPDATED: {text: '제안 갱신', tone: 'dim'},
  COMMAND_UPDATED: {text: '명령 실패', tone: 'bad'},
  VEHICLE_PROBLEM: {text: '기체 문제', tone: 'bad'},
  INPUT_REJECTED: {text: '입력 거부', tone: 'bad'},
};

export function eventText(type: string, detail?: string | null): {text: string; tone: Tone} {
  if (type === 'PROPOSAL_DECIDED') {
    if (detail === 'APPROVE') return {text: '제안 승인', tone: 'ok'};
    if (detail === 'REJECT') return {text: '제안 반려', tone: 'dim'};
  }
  if (type === 'FRESHNESS_CHANGED' && detail) {
    const f = FRESHNESS[detail];
    if (f) return {text: `통신 ${f.label}`, tone: f.tone === 'ok' ? 'ok' : f.tone};
  }
  if (type === 'LOST_SUSPECTED' && detail && !Number.isNaN(Number(detail))) {
    return {text: `두절 의심 · ${Math.round(Number(detail))}초 무응답`, tone: 'bad'};
  }
  const base = EVENT_LABEL[type] ?? {text: type, tone: 'dim' as Tone};
  return {text: detail && type !== 'PROPOSAL_DECIDED' ? `${base.text} · ${detail}` : base.text, tone: base.tone};
}

export function fmtT(t: number): string {
  const s = Math.max(0, Math.floor(t));
  const hh = String(Math.floor(s / 3600)).padStart(2, '0');
  const mm = String(Math.floor((s % 3600) / 60)).padStart(2, '0');
  const ss = String(s % 60).padStart(2, '0');
  return `T+${hh}:${mm}:${ss}`;
}

/** One identity hue per vehicle, stable by sorted id. Status colours are separate. */
export const UNIT_HEX = ['#5ab4ff', '#ffa04a', '#4cf58e', '#bb90ff', '#ff70cb', '#9fe9ff', '#ffe066', '#ff8f8f'];
export function unitColors(ids: string[]): Map<string, string> {
  return new Map([...ids].sort().map((id, i) => [id, UNIT_HEX[i % UNIT_HEX.length]]));
}
