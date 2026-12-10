import {Badge} from '@astryxdesign/core/Badge';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Heading} from '@astryxdesign/core/Heading';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Table, pixel, proportional} from '@astryxdesign/core/Table';
import {Text} from '@astryxdesign/core/Text';
import type {AssetRow, EventRow, ProposalRow, Role, Snapshot, TaskRow} from './api';
import {PROPOSAL, RISK, TASK, fmtT, freshnessBadge} from './labels';

const num = (v: number | null | undefined, d = 0, unit = '') =>
  v === null || v === undefined ? '—' : `${v.toFixed(d)}${unit}`;

export function FleetPanel(props: {
  assets: AssetRow[];
  selected: string | null;
  onSelect: (id: string) => void;
}) {
  const {assets, selected, onSelect} = props;
  const sel = assets.find((a) => a.asset_id === selected) ?? null;
  return (
    <VStack gap={4}>
      <Table
        data={assets}
        idKey="asset_id"
        density="compact"
        textOverflow="truncate"
        columns={[
          {
            key: 'asset_id',
            header: '기체',
            width: proportional(1.2, {minWidth: 90}),
            renderCell: (a: AssetRow) => (
              <Button
                variant={a.asset_id === selected ? 'primary' : 'ghost'}
                size="sm"
                label={a.asset_id}
                clickAction={() => onSelect(a.asset_id)}
              />
            ),
          },
          {
            key: 'freshness',
            header: '상태',
            width: proportional(1.2, {minWidth: 90}),
            renderCell: (a: AssetRow) => {
              const b = freshnessBadge(a.freshness);
              return <Badge variant={b.variant} label={b.label} />;
            },
          },
          {key: 'age', header: '최종 수신', width: pixel(80), renderCell: (a: AssetRow) => num(a.age_s, 0, 's')},
          {key: 'battery', header: '전지', width: pixel(60), renderCell: (a: AssetRow) => num(a.battery_pct, 0, '%')},
        ]}
      />
      {sel ? <AssetDetail a={sel} /> : (
        <EmptyState isCompact title="기체를 선택하세요" description="표의 기체 이름이나 3D 화면의 기체를 누르면 상세가 보입니다." />
      )}
    </VStack>
  );
}

function AssetDetail({a}: {a: AssetRow}) {
  const rows: [string, string][] = [
    ['종류', a.kind],
    ['임무 / 상태', `${a.task_id || '—'} · ${a.state ?? '—'}`],
    ['추정 위치 (동, 북)', a.est ? `${a.est.e.toFixed(0)}, ${a.est.n.toFixed(0)} m` : '—'],
    ['위치 불확실성 (95%)', a.est ? `± ${a.est.r95.toFixed(1)} m` : '—'],
    ['수심', num(a.depth_m, 1, ' m')],
    ['속도 / 방위', `${num(a.speed_mps, 1, ' m/s')} · ${num(a.heading_deg, 0, '°')}`],
    ['수온', num(a.water_temp_c, 1, ' °C')],
  ];
  return (
    <VStack gap={2}>
      <Heading level={3}>{a.asset_id} 상세</Heading>
      {rows.map(([k, v]) => (
        <HStack key={k} justify="between" gap={3}>
          <Text type="supporting">{k}</Text>
          <Text type="code">{v}</Text>
        </HStack>
      ))}
    </VStack>
  );
}

export function TasksPanel({tasks}: {tasks: TaskRow[]}) {
  const done = tasks.filter((t) => t.status === 'DONE').length;
  return (
    <VStack gap={3}>
      <HStack justify="between">
        <Heading level={3}>측선 {tasks.length}개</Heading>
        <Text type="supporting">완료 {done}</Text>
      </HStack>
      <Table
        data={tasks}
        idKey="task_id"
        density="compact"
        columns={[
          {key: 'task_id', header: '측선', width: proportional(1.2, {minWidth: 80})},
          {key: 'assignee', header: '담당', renderCell: (t: TaskRow) => t.assignee ?? '—'},
          {
            key: 'status',
            header: '상태',
            width: proportional(1.2, {minWidth: 90}),
            renderCell: (t: TaskRow) => <Badge variant={TASK[t.status].variant} label={TASK[t.status].label} />,
          },
        ]}
      />
    </VStack>
  );
}

function commandSummary(p: ProposalRow): string {
  const by = new Map<string, number>();
  for (const c of p.commands ?? []) by.set(`${c.target} ${c.type}`, (by.get(`${c.target} ${c.type}`) ?? 0) + 1);
  return [...by].map(([k, n]) => `${k} ×${n}`).join(' · ');
}

export function InboxPanel(props: {
  proposals: ProposalRow[];
  role: Role;
  busy: string | null;
  error: string | null;
  onDecide: (id: string, decision: 'APPROVE' | 'REJECT') => void;
}) {
  const {proposals, role, busy, error, onDecide} = props;
  const open = proposals.filter((p) => p.status === 'OPEN');
  const closed = proposals.filter((p) => p.status !== 'OPEN').reverse();
  const canAct = role !== 'viewer';
  return (
    <VStack gap={4}>
      {error ? <Badge variant="error" label={error} /> : null}
      {open.length === 0 ? (
        <EmptyState isCompact title="승인 대기 중인 제안이 없습니다" description="새 제안이 생기면 여기에 표시됩니다." />
      ) : (
        open.map((p) => (
          <Card key={p.proposal_id}>
            <VStack gap={3}>
              <HStack justify="between" align="center" gap={2}>
                <Heading level={3}>{p.reason}</Heading>
                <Badge variant="warning" label={RISK[p.risk_level] ?? p.risk_level} />
              </HStack>
              <Text type="supporting">{commandSummary(p) || '명령 없음'}</Text>
              {p.created_t != null ? <Text type="supporting">제안 {fmtT(p.created_t)}</Text> : null}
              <HStack gap={2}>
                <Button
                  variant="primary"
                  label="승인"
                  isDisabled={!canAct || busy === p.proposal_id}
                  clickAction={() => onDecide(p.proposal_id, 'APPROVE')}
                />
                <Button
                  variant="secondary"
                  label="반려"
                  isDisabled={!canAct || busy === p.proposal_id}
                  clickAction={() => onDecide(p.proposal_id, 'REJECT')}
                />
              </HStack>
              {canAct ? null : <Text type="supporting">열람 권한으로는 승인할 수 없습니다.</Text>}
            </VStack>
          </Card>
        ))
      )}
      {closed.length > 0 ? (
        <>
          <Divider />
          <Heading level={3}>처리된 제안</Heading>
          <Table
            data={closed}
            idKey="proposal_id"
            density="compact"
            textOverflow="truncate"
            columns={[
              {key: 'reason', header: '내용', width: proportional(2, {minWidth: 120})},
              {
                key: 'status',
                header: '결과',
                width: pixel(90),
                renderCell: (p: ProposalRow) => <Badge variant={PROPOSAL[p.status].variant} label={PROPOSAL[p.status].label} />,
              },
            ]}
          />
        </>
      ) : null}
    </VStack>
  );
}

export function EventsPanel({events}: {events: Snapshot['events']}) {
  const rows: EventRow[] = [...events].reverse();
  if (rows.length === 0) return <EmptyState isCompact title="기록된 이벤트가 없습니다" />;
  return (
    <Table
      data={rows}
      idKey="seq"
      density="compact"
      textOverflow="truncate"
      columns={[
        {key: 'seq', header: '#', width: pixel(56)},
        {key: 't', header: '시각', width: pixel(96), renderCell: (e: EventRow) => fmtT(e.t)},
        {key: 'type', header: '종류', width: proportional(2, {minWidth: 140})},
        {key: 'asset_id', header: '대상', width: pixel(76), renderCell: (e: EventRow) => e.asset_id ?? '—'},
      ]}
    />
  );
}
