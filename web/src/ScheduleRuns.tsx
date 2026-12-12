import { Button } from 'antd';
import { RefreshCw } from 'lucide-react';
import { useEffect, useState } from 'react';
import { formatScheduleTime, getScheduleRuns, type ScheduleSummary, type ScheduleRun } from './schedules';

const runStatuses: Record<ScheduleRun['status'], string> = {
  pending: '待投递',
  enqueued: '已入队',
  completed: '已完成',
  skipped_overlap: '跳过重叠',
};

const outcomes = { normal: '正常', abnormal: '异常', unknown: '结果未知' };

function RunResult({ result }: { result: NonNullable<ScheduleRun['result']> }) {
  const { outcome, summary, evidence, failure_reason: failureReason } = result;
  const verdict = outcome === 'normal' || outcome === 'abnormal' || outcome === 'unknown' ? outcomes[outcome] : null;
  const findings = Array.isArray(evidence) ? evidence.filter((item): item is string => typeof item === 'string') : [];
  return <div className="schedule-run-result">
    {verdict && <span className="schedule-run-badge" data-outcome={outcome}>{verdict}</span>}
    {typeof summary === 'string' && <p>{summary}</p>}
    {typeof failureReason === 'string' && <p className="schedule-run-failure">失败原因：{failureReason}</p>}
    {!!findings.length && <details>
      <summary>证据（{findings.length} 条）</summary>
      <ul>{findings.map((evidenceItem, index) => <li key={index}>{evidenceItem}</li>)}</ul>
    </details>}
    {!verdict && typeof summary !== 'string' && typeof failureReason !== 'string' && !findings.length &&
      <pre>{JSON.stringify(result, null, 2)}</pre>}
  </div>;
}

export default function ScheduleRuns({ schedule, projectName }: { schedule: ScheduleSummary; projectName: string }) {
  const [request, setRequest] = useState<{ before?: string }>({});
  const [runs, setRuns] = useState<ScheduleRun[]>([]);
  const [nextBefore, setNextBefore] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError('');
    void getScheduleRuns(schedule, controller.signal, request.before).then((page) => {
      if (controller.signal.aborted) return;
      setRuns((previous) => request.before ? [...previous, ...page.runs] : page.runs);
      setNextBefore(page.next_before);
    }).catch((failure) => {
      if (!controller.signal.aborted) {
        setError(failure instanceof TypeError ? '读取执行记录失败，请检查连接。' : failure.message);
      }
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [schedule, request]);

  return <section aria-busy={loading} className="schedule-runs">
    <div className="schedule-runs-heading">
      <div><h3>执行记录</h3><p>{projectName} · {schedule.timezone_name}</p></div>
      <Button icon={<RefreshCw size={15} aria-hidden="true" />} disabled={loading} onClick={() => setRequest({})}>刷新记录</Button>
    </div>
    {loading && <p className="schedule-run-message" role="status">正在读取执行记录…</p>}
    {error && <div className="schedule-run-message schedule-run-failure" role="alert">
      {error} <button type="button" className="text-button" onClick={() => setRequest({ ...request })}>重试</button>
    </div>}
    {!loading && !error && !runs.length && <p className="schedule-run-message">这项任务还没有执行记录。</p>}
    {!!runs.length && <ol className="schedule-run-list">{runs.map((run) => <li key={run.run_id}>
      <header>
        <h4><time dateTime={run.scheduled_at}>{formatScheduleTime(run.scheduled_at, schedule.timezone_name)}</time></h4>
        <span className="schedule-run-badge">{runStatuses[run.status]}</span>
      </header>
      {run.finished_at && <p className="schedule-run-finished">
        结束于 <time dateTime={run.finished_at}>{formatScheduleTime(run.finished_at, schedule.timezone_name)}</time>
      </p>}
      {run.result && <RunResult result={run.result} />}
      {run.status === 'skipped_overlap' && <p className="schedule-run-message">上一次巡检尚未结束，本次跳过。</p>}
      {run.status === 'completed' && !run.result && <p className="schedule-run-message">本次执行没有已保存的结果。</p>}
    </li>)}</ol>}
    {nextBefore && !error && <Button className="schedule-runs-more" disabled={loading}
      onClick={() => setRequest({ before: nextBefore })}>加载更早记录</Button>}
  </section>;
}
