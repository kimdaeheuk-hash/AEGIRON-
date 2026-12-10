// MAI-OS operations console. Frame: AppShell + TopNav, with Layout panels either side of
// the 3D picture (fleet and missions on the left, approvals and events on the right) and
// the replay bar in the footer.

import {useCallback, useEffect, useState} from 'react';
import {AppShell} from '@astryxdesign/core/AppShell';
import {Badge} from '@astryxdesign/core/Badge';
import {Button} from '@astryxdesign/core/Button';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Heading} from '@astryxdesign/core/Heading';
import {Layout, LayoutContent, LayoutFooter, LayoutPanel} from '@astryxdesign/core/Layout';
import {SegmentedControl, SegmentedControlItem} from '@astryxdesign/core/SegmentedControl';
import {Slider} from '@astryxdesign/core/Slider';
import {HStack, StackItem, VStack} from '@astryxdesign/core/Stack';
import {Switch} from '@astryxdesign/core/Switch';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Text} from '@astryxdesign/core/Text';
import {TopNav} from '@astryxdesign/core/TopNav';
import {ApiError, DEMO_TOKENS, api, useLive, useReplay} from '../api';
import type {Role, Seabed} from '../api';
import {ROLE_LABEL, fmtT} from '../labels';
import {EventsPanel, FleetPanel, InboxPanel, TasksPanel} from '../panels';
import Scene3D from '../Scene3D';
import {PROJECT} from '../project';

const SPEEDS = ['1', '10', '30', '100'];

export default function Console() {
  const [role, setRole] = useState<Role>('operator');
  const token = DEMO_TOKENS[role];
  const [showTruth, setShowTruth] = useState(false);
  const {snap: live, connected} = useLive(token, showTruth);
  const [seabed, setSeabed] = useState<Seabed | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [replaySeq, setReplaySeq] = useState<number | null>(null);
  const replay = useReplay(token, replaySeq);
  const [leftTab, setLeftTab] = useState('fleet');
  const [rightTab, setRightTab] = useState('inbox');
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    api<Seabed>(token, '/api/seabed')
      .then((s) => alive && setSeabed(s))
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, [token]);

  const snap = live;
  const openCount = snap?.proposals.filter((p) => p.status === 'OPEN').length ?? 0;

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

  const control = async (body: {speed?: number; paused?: boolean}): Promise<void> => {
    try {
      await api(token, '/api/sim/control', {method: 'POST', body});
    } catch {
      /* the next snapshot shows the real state */
    }
  };

  const canControl = role !== 'viewer';
  const sliderMax = Math.max(snap?.seq ?? 1, 1);

  return (
    <AppShell
      contentPadding={0}
      topNav={
        <TopNav
          heading={<Heading level={1}>{PROJECT.name}</Heading>}
          startContent={<Text type="supporting">{PROJECT.description}{snap ? ` · ${snap.scenario}` : ''}</Text>}
          centerContent={
            snap ? (
              <HStack gap={3} align="center">
                <Text type="code">{fmtT(replay ? replay.t : snap.t)}</Text>
                <Badge
                  variant={replaySeq !== null ? 'warning' : snap.paused ? 'neutral' : 'success'}
                  label={replaySeq !== null ? `재생 #${replaySeq}` : snap.paused ? '일시정지' : `실시간 ×${snap.speed}`}
                />
              </HStack>
            ) : undefined
          }
          endContent={
            <HStack gap={3} align="center">
              <Badge variant={connected ? 'success' : 'error'} label={connected ? '연결됨' : '연결 끊김'} />
              <SegmentedControl label="권한" size="sm" value={role} onChange={(v) => setRole(v as Role)}>
                {(Object.keys(ROLE_LABEL) as Role[]).map((r) => (
                  <SegmentedControlItem key={r} value={r} label={ROLE_LABEL[r]} />
                ))}
              </SegmentedControl>
            </HStack>
          }
        />
      }>
      <Layout
        height="fill"
        start={
          <LayoutPanel width={440} hasDivider isScrollable label="함대와 임무" padding={4}>
            <VStack gap={4}>
              <TabList size="sm" value={leftTab} onChange={setLeftTab} hasDivider>
                <Tab value="fleet" label="함대" />
                <Tab value="tasks" label="임무" />
              </TabList>
              {!snap ? (
                <EmptyState isCompact title="서버에 연결 중입니다" />
              ) : leftTab === 'fleet' ? (
                <FleetPanel assets={snap.assets} selected={selected} onSelect={setSelected} />
              ) : (
                <TasksPanel tasks={snap.tasks} />
              )}
            </VStack>
          </LayoutPanel>
        }
        content={
          <LayoutContent padding={0}>
            <Scene3D
              snap={snap}
              seabed={seabed}
              replay={replay}
              showTruth={showTruth}
              selected={selected}
              onSelect={setSelected}
            />
          </LayoutContent>
        }
        end={
          <LayoutPanel width={400} hasDivider isScrollable label="승인함과 이벤트" padding={4}>
            <VStack gap={4}>
              <TabList size="sm" value={rightTab} onChange={setRightTab} hasDivider>
                <Tab value="inbox" label={openCount > 0 ? `승인함 (${openCount})` : '승인함'} />
                <Tab value="events" label="이벤트" />
              </TabList>
              {!snap ? null : rightTab === 'inbox' ? (
                <InboxPanel proposals={snap.proposals} role={role} busy={busy} error={error} onDecide={decide} />
              ) : (
                <EventsPanel events={snap.events} />
              )}
            </VStack>
          </LayoutPanel>
        }
        footer={
          <LayoutFooter hasDivider padding={3}>
            <HStack gap={4} align="center">
              <StackItem size="fill">
              <Slider
                label="기록 되감기"
                valueDisplay="text"
                min={1}
                max={sliderMax}
                step={1}
                value={Math.min(replaySeq ?? sliderMax, sliderMax)}
                formatValue={(v) => `#${v}`}
                isDisabled={!snap}
                onChange={(v: number) => setReplaySeq(v >= sliderMax ? null : v)}
              />
              </StackItem>
              <Button
                variant={replaySeq === null ? 'secondary' : 'primary'}
                label="실시간으로"
                isDisabled={replaySeq === null}
                clickAction={() => setReplaySeq(null)}
              />
              <Button
                label={snap?.paused ? '재개' : '일시정지'}
                isDisabled={!canControl || !snap}
                clickAction={() => control({paused: !snap?.paused})}
              />
              <SegmentedControl
                label="시뮬레이션 배속"
                size="sm"
                value={String(snap?.speed ?? 10)}
                onChange={(v) => void control({speed: Number(v)})}
                isDisabled={!canControl || !snap}>
                {SPEEDS.map((s) => (
                  <SegmentedControlItem key={s} value={s} label={`×${s}`} />
                ))}
              </SegmentedControl>
              <Switch label="시뮬레이터 실제 위치" value={showTruth} onChange={setShowTruth} />
            </HStack>
          </LayoutFooter>
        }
      />
    </AppShell>
  );
}
