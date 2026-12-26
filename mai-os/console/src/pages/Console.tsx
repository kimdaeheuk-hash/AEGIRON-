// MAI-OS operations console: a full-bleed 3D picture with glass HUD panels over it.
// Top bar = mission clock and fleet gauges; left = selected unit; right = approvals, units
// and event feed; bottom = lane plan, replay and sim controls.

import {useCallback, useEffect, useMemo, useState} from 'react';
import {ApiError, DEMO_TOKENS, api, useLive, useReplay} from '../api';
import type {Role, Seabed} from '../api';
import {AssetPanel, PlanPanel, RosterPanel, TopBar} from '../hud';
import {fmtT, unitColors} from '../labels';
import Scene3D from '../Scene3D';

export default function Console() {
  const [role, setRole] = useState<Role>('operator');
  const token = DEMO_TOKENS[role];
  const [showTruth, setShowTruth] = useState(false);
  const {snap, connected} = useLive(token, showTruth);
  const [seabed, setSeabed] = useState<Seabed | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [replaySeq, setReplaySeq] = useState<number | null>(null);
  const replay = useReplay(token, replaySeq);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [acked, setAcked] = useState<string[]>([]);

  useEffect(() => {
    let alive = true;
    api<Seabed>(token, '/api/seabed')
      .then((s) => alive && setSeabed(s))
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, [token]);

  const colors = useMemo(() => unitColors((snap?.assets ?? []).map((a) => a.asset_id)), [snap?.assets]);

  // default selection: the first unit, until the operator picks another
  const selected = picked ?? snap?.assets[0]?.asset_id ?? null;
  const asset = snap?.assets.find((a) => a.asset_id === selected) ?? null;

  const lost = snap?.assets.filter((a) => a.freshness === 'LOST_SUSPECT' && !acked.includes(a.asset_id)) ?? [];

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
        const r = await api<{proposal_id: string | null}>(token, `/api/assets/${assetId}/reassign`, {method: 'POST'});
        setNotice(r.proposal_id ? '재배정 제안을 승인함에 올렸습니다.' : '재배정할 측선이 없습니다.');
      } catch (e) {
        setNotice(e instanceof ApiError ? `처리할 수 없음: ${e.message}` : '서버에 연결할 수 없습니다');
      } finally {
        setBusy(null);
      }
    },
    [token],
  );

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
        onSelect={setPicked}
      />
      <div className={`alert ${lost.length ? 'on' : ''}`} role="alert">
        {lost.length ? (
          <>
            <b>COMMS LOST</b>
            {lost.map((a) => a.asset_id).join(', ')} 두절 의심 · {fmtT(snap?.t ?? 0)}
            <div style={{marginTop: 8, display: 'flex', gap: 8}}>
              <button onClick={() => setPicked(lost[0].asset_id)}>기체 보기</button>
              <button onClick={() => setAcked((x) => [...x, ...lost.map((a) => a.asset_id)])}>확인</button>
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
        onSelect={setPicked}
        role={role}
        busy={busy}
        error={error}
        onDecide={(id, d) => void decide(id, d)}
      />
      <PlanPanel
        tasks={tasks}
        colors={colors}
        selected={selected}
        onSelect={setPicked}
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
