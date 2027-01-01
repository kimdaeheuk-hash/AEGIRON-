// MAI-OS operations console: a full-bleed 3D picture with glass HUD panels over it.
// Top bar = mission clock and fleet gauges; left = selected unit; right = approvals, units
// and event feed; bottom = lane plan, replay and sim controls.

import {useCallback, useEffect, useMemo, useState} from 'react';
import {ApiError, DEMO_TOKENS, api, useLive, useReplay} from '../api';
import type {OrderType, Role, Seabed} from '../api';
import {AssetPanel, PlanPanel, RosterPanel, TopBar} from '../hud';
import {fmtT, unitColors} from '../labels';
import Scene3D from '../Scene3D';

const WHY_NOT: Record<string, string> = {
  OPEN: '이미 승인함에 이 기체의 재배정 제안이 있습니다.',
  NO_CANDIDATE: '넘겨받을 기체가 없습니다. 통신되는 기체가 생기면 자동으로 제안합니다.',
  NO_LANES: '재배정할 측선이 없습니다.',
};

export default function Console() {
  const [role, setRole] = useState<Role>('operator');
  const token = DEMO_TOKENS[role];
  const [showTruth, setShowTruth] = useState(false);
  const {snap, connected} = useLive(token, showTruth);
  const [seabed, setSeabed] = useState<Seabed | null>(null);
  // undefined = nothing chosen yet, null = the operator closed the selection
  const [picked, setPicked] = useState<string | null | undefined>(undefined);
  const [replaySeq, setReplaySeq] = useState<number | null>(null);
  const replay = useReplay(token, replaySeq);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [acked, setAcked] = useState<string[]>([]);

  // the chart is needed for the seabed and the lanes: ask again after a failed start
  const haveSeabed = seabed !== null;
  useEffect(() => {
    if (!connected || haveSeabed) return;
    let alive = true;
    api<Seabed>(token, '/api/seabed')
      .then((s) => alive && setSeabed(s))
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, [token, connected, haveSeabed]);

  const colors = useMemo(() => unitColors((snap?.assets ?? []).map((a) => a.asset_id)), [snap?.assets]);

  // default selection: the first unit, until the operator picks another
  const selected = picked === undefined ? (snap?.assets[0]?.asset_id ?? null) : picked;
  const asset = snap?.assets.find((a) => a.asset_id === selected) ?? null;

  // "seen" holds for one loss only: a vehicle that came back and is lost again alarms again
  const lostNow = snap?.assets.filter((a) => a.freshness === 'LOST_SUSPECT').map((a) => a.asset_id) ?? [];
  if (snap && acked.some((id) => !lostNow.includes(id))) setAcked(acked.filter((id) => lostNow.includes(id)));
  const lost = lostNow.filter((id) => !acked.includes(id));

  const select = useCallback((id: string | null) => {
    setPicked(id);
    setNotice(null); // it was about the unit selected before
  }, []);

  const decide = useCallback(
    async (id: string, decision: 'APPROVE' | 'REJECT') => {
      if (!snap) return;
      setBusy(id);
      setError(null);
      try {
        // report the event seq this screen was showing, so the audit log can tell later
        // whether the decision was made on stale information
        await api(token, `/api/proposals/${id}/decision`, {
          method: 'POST',
          body: {decision, seen_state_ref: snap.seq},
        });
      } catch (e) {
        setError(e instanceof ApiError ? `처리할 수 없음: ${e.message}` : '서버에 연결할 수 없습니다');
      } finally {
        setBusy(null);
      }
    },
    [snap, token],
  );

  const reassign = useCallback(
    async (assetId: string) => {
      setBusy(`reassign:${assetId}`);
      setNotice(null);
      try {
        const r = await api<{proposal_id: string | null; why_not: string | null}>(token, `/api/assets/${assetId}/reassign`, {method: 'POST'});
        setNotice(r.proposal_id ? '재배정 제안을 승인함에 올렸습니다.' : (WHY_NOT[r.why_not ?? ''] ?? WHY_NOT.NO_LANES));
      } catch (e) {
        setNotice(e instanceof ApiError ? `처리할 수 없음: ${e.message}` : '서버에 연결할 수 없습니다');
      } finally {
        setBusy(null);
      }
    },
    [token],
  );

  const [orderBusy, setOrderBusy] = useState<string | null>(null);
  const [orderError, setOrderError] = useState<string | null>(null);
  const order = useCallback(
    async (assetId: string, type: OrderType, depthM?: number) => {
      setOrderBusy(`${type}:${assetId}`);
      setOrderError(null);
      try {
        await api(token, `/api/assets/${encodeURIComponent(assetId)}/order`, {method: 'POST', body: {type, depth_m: depthM}});
      } catch (e) {
        // a stop that did not go out must be impossible to miss
        const why = e instanceof ApiError ? e.message : '서버에 연결할 수 없습니다';
        setOrderError(`${assetId}: 명령이 나가지 않았습니다 (${why})`);
      } finally {
        setOrderBusy(null);
      }
    },
    [token],
  );

  const repropose = useCallback(async () => {
    setBusy('plan');
    setError(null);
    try {
      await api(token, '/api/plan/propose', {method: 'POST'});
    } catch (e) {
      setError(e instanceof ApiError ? `처리할 수 없음: ${e.message}` : '서버에 연결할 수 없습니다');
    } finally {
      setBusy(null);
    }
  }, [token]);

  const control = async (body: {speed?: number; paused?: boolean}): Promise<void> => {
    try {
      await api(token, '/api/sim/control', {method: 'POST', body});
    } catch {
      /* the next snapshot shows the real state */
    }
  };

  const tasks = replay ? replay.tasks : (snap?.tasks ?? []);

  return (
    <>
      <Scene3D
        snap={snap}
        seabed={seabed}
        replay={replay}
        showTruth={showTruth}
        selected={selected}
        colors={colors}
        onSelect={select}
      />
      <div className={`alert ${lost.length ? 'on' : ''}`} role="alert">
        {lost.length ? (
          <>
            <b>COMMS LOST</b>
            {lost.join(', ')} 두절 의심 · {fmtT(snap?.t ?? 0)}
            <div style={{marginTop: 8, display: 'flex', gap: 8}}>
              <button onClick={() => select(lost[0])}>기체 보기</button>
              <button onClick={() => setAcked((x) => [...x, ...lost])}>확인</button>
            </div>
          </>
        ) : null}
      </div>
      <TopBar
        snap={snap}
        connected={connected}
        replaySeq={replaySeq}
        replayT={replay?.t ?? null}
        role={role}
        onRole={setRole}
      />
      <AssetPanel
        asset={asset}
        proposals={snap?.proposals ?? []}
        orderBusy={orderBusy}
        orderError={orderError}
        onOrder={(id, t, d) => void order(id, t, d)}
        color={(asset && colors.get(asset.asset_id)) || '#9fe9ff'}
        role={role}
        busy={busy?.startsWith('reassign:') ?? false}
        notice={notice}
        onReassign={(id) => void reassign(id)}
      />
      <RosterPanel
        snap={snap}
        colors={colors}
        selected={selected}
        onSelect={select}
        role={role}
        busy={busy}
        error={error ?? (snap?.store_error ? `기록 저장 실패 (운용은 계속됩니다): ${snap.store_error}` : null)}
        onRepropose={() => void repropose()}
        onDecide={(id, d) => void decide(id, d)}
      />
      <PlanPanel
        chart={seabed?.source}
        tasks={tasks}
        colors={colors}
        selected={selected}
        onSelect={select}
        snap={snap}
        canControl={role !== 'viewer'}
        onControl={(b) => void control(b)}
        replaySeq={replaySeq}
        onReplay={setReplaySeq}
        showTruth={showTruth}
        onTruth={setShowTruth}
      />
    </>
  );
}
