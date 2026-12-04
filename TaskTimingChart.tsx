import { useEffect, useId, useState } from 'react';
import './task_timing.css';

type Placement = 'prepared' | 'movable' | 'required' | 'wait' | 'unknown';
type Phase = {
  id: string; label: string; start_ms: number; end_ms: number; duration_ms: number;
  placement: Placement; clock: string; note: string;
};
type Run = {
  run_id: string; mode: string; status: string; source: string; clock: string;
  started_at: string | null; sale_offset_ms: number | null; duration_ms: number | null;
  measured_ms: number; phases: Phase[]; open_phase: string | null; notes: string[];
  observations: { label: string; value_ms: number; note: string }[];
};
type TaskTiming = { task_id: string; status: string; runs: Run[] };
type Props = { taskId: string; taskStatus: string };

const stateNames: Record<string, string> = {
  succeeded: '已生成订单', paid_verified: '付款已核验', failed: '本场结束', stopped: '已停止',
  waiting_human: '待人工处理', interrupted: '运行中断', unknown: '终态待核实', running: '运行中',
};
const placementNames: Record<Placement, string> = {
  prepared: '已前置', movable: '可前置', required: '现场执行', wait: '等待', unknown: '待确认',
};
const liveStates = new Set(['preparing', 'reserving', 'preparing_cart', 'preparing_checkout', 'scheduled',
  'running', 'submitting', 'entering_payment', 'locking', 'verifying']);
const colors = ['#6555bf', '#297a87', '#bb682e', '#5179b6', '#9b5682', '#697744', '#99701e', '#687384'];
const previewCount = 8;
const stamp = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit',
  minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});

function runName(run: Run, i: number, count: number) {
  const value = Date.parse(run.started_at || '');
  const kind = run.source === 'legacy' ? '历史日志' : run.mode === 'reconcile' ? '恢复核验' : stateNames[run.status] || run.status;
  return `第 ${count - i} 次 · ${Number.isFinite(value) ? stamp.format(value) + ' · ' : ''}${kind}`;
}

function duration(ms: number | null | undefined) {
  if (ms == null || !Number.isFinite(ms)) return '—';
  if (Math.abs(ms) < 1000) return Number(ms.toFixed(3)) + ' 毫秒';
  if (Math.abs(ms) < 60000) return Number((ms / 1000).toFixed(3)) + ' 秒';
  return Math.floor(ms / 60000) + ' 分 ' + Number(((ms % 60000) / 1000).toFixed(2)) + ' 秒';
}

function RunChart({ run }: { run: Run }) {
  const [afterSale, setAfterSale] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const [expandedIndex, setExpandedIndex] = useState<number | null>(null);
  const prefix = useId();
  const phases = run.phases.filter(p => Number.isFinite(p.start_ms) && Number.isFinite(p.end_ms)
    && p.start_ms >= 0 && p.end_ms >= p.start_ms);
  const end = phases.reduce((max, p) => Math.max(max, p.end_ms), Math.max(0, run.duration_ms ?? 0));
  const sale = run.sale_offset_ms;
  const zoomable = sale != null && Number.isFinite(sale) && sale > 0 && sale < end;
  const start = afterSale && zoomable ? sale : 0;
  const segments = phases.map((phase, index) => ({
    phase, index, from: Math.max(phase.start_ms, start), to: Math.min(phase.end_ms, end),
  })).filter(({ phase, from, to }) => to > from || (phase.start_ms === phase.end_ms && from === to));
  const hasWidths = segments.some(segment => segment.to > segment.from) && end > start;
  const unmeasured = end - start - segments.reduce((total, s) => total + s.to - s.from, 0);
  const saleVisible = sale != null && Number.isFinite(sale) && sale >= start && sale <= end && end > start;
  const ordered = segments.filter(s => s.to > s.from).sort((a, b) => (b.to - b.from) - (a.to - a.from));
  const longest = ordered.find(s => ['prepared', 'movable', 'required'].includes(s.phase.placement));
  const waiting = ordered.find(s => s.phase.placement === 'wait');
  function selectRange(value: boolean) {
    if (value !== afterSale) {
      setAfterSale(value);
      setShowAll(false);
      setExpandedIndex(null);
    }
  }
  function share(ms: number) {
    const pct = ms / (end - start) * 100;
    return pct < 0.1 ? '不足 0.1%' : Number(pct.toFixed(1)) + '%';
  }
  return <>
    <div className="tt-metrics">
      <span>本次运行 <strong>{duration(run.duration_ms)}</strong></span>
      <span>已测阶段 <strong>{duration(run.measured_ms)}</strong></span>
      {run.source === 'legacy' && <span>历史日志估算</span>}
      {run.clock === 'wall' && run.source !== 'legacy' && <span>系统时间估算</span>}
    </div>
    {zoomable && <div className="tt-view" role="group" aria-label="时间轴范围">
      <button type="button" aria-pressed={!afterSale} onClick={() => selectRange(false)}>全程</button>
      <button type="button" aria-pressed={afterSale} onClick={() => selectRange(true)}>开售后</button>
    </div>}
    {hasWidths ? <div className="tt-plot">
      <div className="tt-track" data-timing-bar="" role="img"
        aria-label={`阶段堆叠时间轴，${start ? '从开售开始' : '从运行开始'}，跨度 ${duration(end - start)}。各阶段时长见下方列表。`}>
        {segments.map(({phase, index, from, to}) => to > from && <span key={index} data-timing-segment=""
          title={`${phase.label} · ${duration(to - from)}`}
          style={{ left: (from - start) / (end - start) * 100 + '%', width: (to - from) / (end - start) * 100 + '%',
            backgroundColor: colors[index % colors.length] }} />)}
        {saleVisible && <i className="tt-sale" style={{left: (sale - start) / (end - start) * 100 + '%'}} />}
      </div>
      <div className="tt-axis"><span>{start ? '开售' : '运行开始'}</span><span>{duration(end - start)}</span></div>
      {unmeasured > 0.01 && <p className="tt-hint">斜纹区间缺少阶段记录，共 {duration(unmeasured)}。</p>}
      {saleVisible && !start && <p className="tt-hint">虚线为开售时刻，距运行开始 {duration(sale)}。</p>}
      {longest && <p className="tt-longest">最长执行阶段为 <strong>{longest.phase.label}</strong>，
        耗时 {duration(longest.to - longest.from)}，占所选区间 {share(longest.to - longest.from)}。</p>}
      {waiting && (!longest || waiting.to - waiting.from > longest.to - longest.from) &&
        <p className="tt-hint">最长等待为 {waiting.phase.label}，耗时 {duration(waiting.to - waiting.from)}，
          占所选区间 {share(waiting.to - waiting.from)}。</p>}
    </div> : <p className="tt-hint">现有记录尚无可绘制的阶段区间。</p>}
    {segments.length > previewCount && <button type="button" className="tt-more"
      aria-expanded={showAll} aria-controls={prefix + '-list'} onClick={() => {
        setShowAll(!showAll);
        setExpandedIndex(null);
      }}>{showAll ? '收起至前 ' + previewCount + ' 个阶段' : '展开全部 ' + segments.length + ' 个阶段'}</button>}
    {segments.length > 0 && <ol className="tt-list" id={prefix + '-list'} aria-label="各阶段耗时与前置建议">
      {(showAll ? segments : segments.slice(0, previewCount)).map(({phase, index, from, to}) => {
        const opened = expandedIndex === index;
        const contentId = prefix + '-phase-' + index;
        return <li key={index}>
          <button className="tt-phase" type="button" aria-expanded={opened} aria-controls={contentId}
            onClick={() => setExpandedIndex(opened ? null : index)}>
            <i aria-hidden="true" style={{backgroundColor: colors[index % colors.length]}} />
            <span>{phase.label}</span><span className="tt-placement">{placementNames[phase.placement] ?? '待确认'}</span>
            <strong>{duration(to - from)}</strong><span className="tt-toggle" aria-hidden="true">{opened ? '−' : '+'}</span>
          </button>
          <div id={contentId} className="tt-note" hidden={!opened}>
            <p>距运行开始 {duration(phase.start_ms)} 至 {duration(phase.end_ms)}，本阶段共 {duration(phase.duration_ms)}。</p>
            {phase.note && <p>{phase.note}</p>}
          </div>
        </li>;
      })}
    </ol>}
    {run.open_phase && <p className="tt-hint">尚无结束时间的阶段：{run.open_phase}</p>}
    {run.observations.length > 0 && <details className="tt-extra">
      <summary>独立测量（{run.observations.length}）</summary>
      <p className="tt-hint">这些测量可能落在同一阶段内，单独列出以避免重复累计。</p>
      <dl>{run.observations.map((o, index) => <div key={index}><dt>{o.label}</dt><dd>{duration(o.value_ms)}</dd>
        {o.note && <dd className="tt-obs-note">{o.note}</dd>}</div>)}</dl>
    </details>}
    {run.notes.length > 0 && <ul className="tt-notes">{run.notes.map((note, index) => <li key={index}>{note}</li>)}</ul>}
  </>;
}

export default function TaskTimingChart({ taskId, taskStatus }: Props) {
  const [data, setData] = useState<TaskTiming | null>(null);
  const [error, setError] = useState('');
  const [selectedId, setSelectedId] = useState('');
  const [revision, setRevision] = useState(0);
  const selectId = useId();
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function load() {
      try {
        const response = await fetch('/api/tasks/' + encodeURIComponent(taskId) + '/performance', {
          credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        if (response.status === 401) {
          setData(null);
          setSelectedId('');
          setError('会话已过期，请重新登录工作台。');
          window.dispatchEvent(new Event('session-expired'));
          return;
        }
        if (!response.ok) throw new Error(response.status === 404 ? '当前工作台尚未载入新版计时，待现有任务结束后重新启动工作台即可查看。' :
          '无法读取这项任务的耗时记录（HTTP ' + response.status + '）。');
        const next: TaskTiming = await response.json();
        if (controller.signal.aborted) return;
        if (next.task_id !== taskId || !Array.isArray(next.runs)) throw new Error('任务耗时记录格式异常。');
        setData(next);
        setError('');
        if (liveStates.has(taskStatus) || liveStates.has(next.status) || next.runs[0]?.status === 'running') {
          timer = setTimeout(load, 3000);
        }
      } catch (err) {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : '工作台连接中断。');
      }
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [taskId, taskStatus, revision]);
  const runs = data?.runs ?? [];
  const run = runs.find(r => r.run_id === selectedId) ?? runs[0];
  return <section className="task-timing" aria-label="任务耗时分解">
    <header><h3>任务耗时分解</h3><button type="button" className="tt-refresh" onClick={() => setRevision(n => n + 1)}>刷新耗时</button></header>
    {error && <p role="status" className="tt-error">{error}</p>}
    {runs.length > 1 && <div className="tt-select"><label htmlFor={selectId}>选择运行</label>
      <select id={selectId} value={run.run_id} onChange={e => setSelectedId(e.target.value)}>
        {runs.map((item, i) => <option key={item.run_id} value={item.run_id}>{runName(item, i, runs.length)}</option>)}
      </select></div>}
    {run ? <RunChart key={run.run_id} run={run} /> : !error && <p className="tt-hint" role="status">{!data ?
      '正在读取耗时记录…' : liveStates.has(taskStatus) ? '正在等待本次运行的首个阶段记录。' : '此任务暂无耗时记录。'}</p>}
  </section>;
}
