import type {Freshness, ProposalStatus, TaskStatus} from './api';

type BadgeVariant = 'neutral' | 'info' | 'success' | 'warning' | 'error';

export const FRESHNESS: Record<string, {label: string; variant: BadgeVariant}> = {
  LIVE: {label: '정상', variant: 'success'},
  STALE: {label: '지연', variant: 'warning'},
  OUT_OF_RANGE: {label: '통신권 밖', variant: 'info'},
  LOST_SUSPECT: {label: '두절 의심', variant: 'error'},
};
export const freshnessBadge = (f: Freshness) =>
  (f && FRESHNESS[f]) || {label: '미수신', variant: 'neutral' as BadgeVariant};

export const TASK: Record<TaskStatus, {label: string; variant: BadgeVariant}> = {
  PLANNED: {label: '계획', variant: 'neutral'},
  ASSIGNED: {label: '배정', variant: 'info'},
  ACTIVE: {label: '수행 중', variant: 'info'},
  DONE: {label: '완료', variant: 'success'},
  ORPHANED: {label: '담당 없음', variant: 'warning'},
};

export const PROPOSAL: Record<ProposalStatus, {label: string; variant: BadgeVariant}> = {
  OPEN: {label: '승인 대기', variant: 'warning'},
  APPROVED: {label: '승인', variant: 'success'},
  REJECTED: {label: '반려', variant: 'neutral'},
  EXPIRED: {label: '만료', variant: 'neutral'},
};

export const RISK: Record<string, string> = {
  L0: 'L0',
  L1: 'L1',
  L2: 'L2',
  L3: 'L3',
};

export const ROLE_LABEL = {viewer: '열람', operator: '운용자', supervisor: '감독자'} as const;

export function fmtT(t: number): string {
  const s = Math.max(0, Math.floor(t));
  const hh = String(Math.floor(s / 3600)).padStart(2, '0');
  const mm = String(Math.floor((s % 3600) / 60)).padStart(2, '0');
  const ss = String(s % 60).padStart(2, '0');
  return `T+${hh}:${mm}:${ss}`;
}
