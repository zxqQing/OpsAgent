export type ScheduleRequest = {
  project_id: string;
  name: string;
  enabled: boolean;
  cron_expr: string;
  timezone_name: string;
  task: string;
};

export type ScheduleSummary = ScheduleRequest & {
  schedule_id: string;
  next_fire_at: string;
};

export type ScheduleRun = {
  run_id: string;
  status: 'pending' | 'enqueued' | 'completed' | 'skipped_overlap';
  scheduled_at: string;
  finished_at: string | null;
  result: Record<string, unknown> | null;
};

type ScheduleRunPage = { runs: ScheduleRun[]; next_before: string | null };

export async function getSchedules(signal: AbortSignal): Promise<ScheduleSummary[]> {
  const response = await fetch('/api/schedules', { signal, cache: 'no-store' }).catch(() => {
    throw new Error('读取任务列表失败，请检查连接。');
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = payload?.detail;
    throw new Error(typeof detail === 'string' ? detail : `读取任务列表失败（HTTP ${response.status}）。`);
  }
  if (!Array.isArray(payload)) throw new Error('服务未返回有效的任务列表。');
  return payload;
}

export async function getScheduleRuns(
  schedule: ScheduleSummary, signal: AbortSignal, before?: string,
): Promise<ScheduleRunPage> {
  const query = new URLSearchParams({ project_id: schedule.project_id });
  if (before) query.set('before', before);
  const response = await fetch(`/api/schedules/${encodeURIComponent(schedule.schedule_id)}/runs?${query}`, { signal });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const detail = payload?.detail;
    throw new Error(typeof detail === 'string' ? detail : `读取执行记录失败（HTTP ${response.status}）。`);
  }
  return response.json();
}

export function formatScheduleTime(value: string, timezone: string) {
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return value;
  try {
    return new Intl.DateTimeFormat('zh-CN', {
      dateStyle: 'medium', timeStyle: 'short', timeZone: timezone,
    }).format(date);
  } catch {
    return date.toISOString();
  }
}

export async function createSchedule(request: ScheduleRequest): Promise<void> {
  const response = await fetch('/api/schedules', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  }).catch(() => {
    throw new Error('连接中断，无法确认任务是否已创建。');
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = payload?.detail;
    const message = Array.isArray(detail) ? detail.map((issue) => issue.msg).filter(Boolean).join('。') : detail;
    throw new Error(typeof message === 'string' && message ? message : `创建任务失败（HTTP ${response.status}）。`);
  }
  if (typeof payload?.schedule_id !== 'string' || typeof payload?.next_fire_at !== 'string') {
    throw new Error('服务未返回创建结果，请确认任务状态后再试。');
  }
}
