import { Button, Input, Modal } from 'antd';
import { Activity, ArrowLeft, BarChart3, CalendarClock, ChevronRight, Database, FileText, Layers, Menu, Plus, Search, ShieldCheck } from 'lucide-react';
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import type { ProjectSummary } from './projects';
import ScheduleRuns from './ScheduleRuns';
import { createSchedule, formatScheduleTime, getSchedules, type ScheduleSummary } from './schedules';
import './schedules.css';

const templates = [
  { name: '服务健康巡检', task: '每天检查关键服务的可用性。', Icon: Activity },
  { name: '容器状态检查', task: '定期汇总异常退出和重启记录。', Icon: Layers },
  { name: '错误日志汇总', task: '每天整理新增错误和出现频次。', Icon: FileText },
  { name: '证书到期提醒', task: '检查证书有效期，提前提醒续签。', Icon: ShieldCheck },
  { name: '资源用量周报', task: '每周汇总 CPU、内存和磁盘用量。', Icon: BarChart3, weekly: true },
  { name: '备份结果核对', task: '每天核对最近的备份是否成功。', Icon: Database },
];

type Template = typeof templates[number];
type Cadence = 'daily' | 'weekly' | 'cron';
const weekdays = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];

function formatCadence(cron: string) {
  const recurring = /^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+([*0-7])$/.exec(cron.trim());
  if (!recurring) return `Cron ${cron}`;
  const [, minute, hour, weekday] = recurring;
  const time = `${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`;
  return weekday === '*' ? `每天 ${time}` : `每${weekdays[Number(weekday) % 7]} ${time}`;
}

function Field({ label, id, children }: { label: string; id: string; children: ReactNode }) {
  return <div className="schedule-field"><label htmlFor={id}>{label}</label>{children}</div>;
}

export default function SchedulesPage({ projects, currentProject, onOpenSidebar }: {
  projects: ProjectSummary[];
  currentProject: string;
  onOpenSidebar: () => void;
}) {
  const [schedules, setSchedules] = useState<ScheduleSummary[]>([]);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState('');
  const [listRequest, setListRequest] = useState(0);
  const [query, setQuery] = useState('');
  const [editor, setEditor] = useState<{ template?: Template }>();
  const [selectedScheduleId, setSelectedScheduleId] = useState<string>();
  const selectedButton = useRef<HTMLButtonElement | null>(null);
  const [cadence, setCadence] = useState<Cadence>('daily');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const projectName = (id: string) => projects.find((project) => project.project_id === id)?.name ?? id;
  const keyword = query.trim().toLocaleLowerCase();
  const hasSchedules = schedules.length > 0;
  const showTemplates = !listLoading && !listError && !hasSchedules;
  const selectedSchedule = schedules.find((schedule) => schedule.schedule_id === selectedScheduleId);
  const matches = (...text: string[]) => text.some((value) => value.toLocaleLowerCase().includes(keyword));
  const visibleTemplates = templates.filter(({ name, task }) => matches(name, task));
  const visibleSchedules = schedules.filter(({ name, task, project_id }) => matches(name, task, projectName(project_id)));

  useEffect(() => {
    const controller = new AbortController();
    void getSchedules(controller.signal).then((items) => {
      if (!controller.signal.aborted) setSchedules(items);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) {
        setListError(failure instanceof Error ? failure.message : '读取任务列表失败。');
      }
    }).finally(() => {
      if (!controller.signal.aborted) setListLoading(false);
    });
    return () => controller.abort();
  }, [listRequest]);

  function reloadSchedules() {
    setListLoading(true);
    setListError('');
    setListRequest((request) => request + 1);
  }

  function openEditor(template?: Template) {
    setCadence(template?.weekly ? 'weekly' : 'daily');
    setError('');
    setNotice('');
    setEditor({ template });
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving) return;

    const form = new FormData(event.currentTarget);
    const field = (name: string) => String(form.get(name) ?? '').trim();
    const name = field('name');
    const project = field('project');
    const task = field('task');
    const timezone = field('timezone');
    const [hour, minute] = field('time').split(':').map(Number);
    const day = cadence === 'weekly' ? field('weekday') : '*';
    const cron = cadence === 'cron' ? field('cron') : `${minute} ${hour} * * ${day}`;
    if (!name || !project || !task || !timezone || cron.length < 9) {
      setError('请填写项目、任务名称、任务说明、时区及有效的执行计划。');
      return;
    }
    setSaving(true);
    setError('');
    try {
      await createSchedule({
        project_id: project, name, task, cron_expr: cron, timezone_name: timezone,
        enabled: form.has('enabled'),
      });
      reloadSchedules();
      setQuery('');
      setNotice(`已创建「${name}」。`);
      setEditor(undefined);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '创建任务失败，请检查连接后重试。');
    } finally {
      setSaving(false);
    }
  }

  return <main className="main schedules-page">
    <header className="schedules-header">
      <div className="schedules-heading">
        <button type="button" className="icon-button mobile-menu" aria-label="打开侧栏" onClick={onOpenSidebar}><Menu size={22} /></button>
        <h1>定时任务</h1>
      </div>
      <div className="schedules-actions">
        <Input aria-label="搜索任务" placeholder="搜索任务" prefix={<Search size={18} aria-hidden="true" />}
          value={query} onChange={(event) => setQuery(event.target.value)} allowClear />
        <Button type="primary" icon={<Plus size={19} aria-hidden="true" />} onClick={() => openEditor()}>新建任务</Button>
      </div>
    </header>
    <div className={`schedules-content${selectedSchedule ? ' has-schedule-detail' : ''}`}>
      {listLoading && <p className="schedule-notice" role="status">正在加载任务…</p>}
      {listError && <p className="schedule-notice" role="alert">
        {listError} <button className="text-button" type="button" onClick={reloadSchedules}>重试</button>
      </p>}
      {showTemplates && !keyword && <section className="schedules-empty" aria-labelledby="schedules-empty-title">
        <CalendarClock aria-hidden="true" />
        <h2 id="schedules-empty-title">安排运维任务</h2>
        <p>按计划执行巡检、汇总日志和发送提醒。</p>
      </section>}
      {notice && <p className="schedule-notice" role="status">{notice}</p>}
      {hasSchedules && <div className={`schedule-workspace${selectedSchedule ? ' is-split' : ''}`}>
        <section aria-label="任务列表" className="schedule-receipts">
          <div className="schedule-list-head" aria-hidden="true">
            <span>任务</span><span>下次运行</span><span>执行计划</span>
          </div>
          {visibleSchedules.length ? <ul>{visibleSchedules.map((schedule) => {
            const selected = selectedScheduleId === schedule.schedule_id;
            return <li key={schedule.schedule_id}>
              <button type="button" className="schedule-receipt" aria-current={selected ? 'true' : undefined}
                onClick={(event) => { selectedButton.current = event.currentTarget; setSelectedScheduleId(schedule.schedule_id); }}>
                <span className="schedule-receipt-name"><strong>{schedule.name}</strong><span>{projectName(schedule.project_id)}</span></span>
                <span className="schedule-receipt-meta">
                  <span className="schedule-receipt-time">
                    {schedule.enabled ? <time dateTime={schedule.next_fire_at}>{formatScheduleTime(schedule.next_fire_at, schedule.timezone_name)}</time> : '已停用'}
                  </span>
                  <span className="schedule-receipt-plan">{formatCadence(schedule.cron_expr)}</span>
                </span>
                <ChevronRight className="schedule-receipt-arrow" size={18} aria-hidden="true" />
              </button>
            </li>;
          })}</ul> : <p className="schedules-no-results" role="status">没有找到匹配的任务。</p>}
        </section>
        {selectedSchedule && <section className="schedule-detail" aria-labelledby="schedule-detail-name">
          <button type="button" className="schedule-back" onClick={() => { setSelectedScheduleId(undefined); selectedButton.current?.focus(); }}>
            <ArrowLeft size={16} aria-hidden="true" />返回列表
          </button>
          <h2 id="schedule-detail-name">{selectedSchedule.name}</h2>
          {selectedSchedule.task && <p className="schedule-detail-task">{selectedSchedule.task}</p>}
          <ScheduleRuns key={selectedSchedule.schedule_id} schedule={selectedSchedule} projectName={projectName(selectedSchedule.project_id)} />
        </section>}
      </div>}
      {showTemplates && !!visibleTemplates.length && <section className="schedule-templates" aria-labelledby="schedule-templates-title">
        <h2 id="schedule-templates-title">常用模板</h2>
        <div className="schedule-template-grid">{visibleTemplates.map((template) => {
          const { Icon, name, task } = template;
          return <button className="schedule-template" type="button" key={name} onClick={() => openEditor(template)}>
            <Icon className="schedule-template-icon" aria-hidden="true" />
            <span><strong>{name}</strong><span>{task}</span></span>
            <ChevronRight size={18} aria-hidden="true" />
          </button>;
        })}</div>
      </section>}
      {showTemplates && keyword && !visibleTemplates.length && <p className="schedules-no-results" role="status">没有找到匹配的模板。</p>}
    </div>
    <Modal title="新建定时任务" open={Boolean(editor)} footer={null} onCancel={() => setEditor(undefined)}
      closable={!saving} maskClosable={false} keyboard={!saving} destroyOnHidden>
      {editor && <form className="schedule-form" onSubmit={(event) => void submit(event)}>
        <Field label="所属项目" id="schedule-project">
          {projects.length ? <select id="schedule-project" name="project" defaultValue={currentProject} required>
            <option value="" disabled>选择项目</option>
            {projects.map(({ project_id, name }) => <option key={project_id} value={project_id}>{name}</option>)}
          </select> : <Input id="schedule-project" name="project" defaultValue={currentProject} placeholder="输入已有项目 ID" maxLength={36} required />}
        </Field>
        <Field label="任务名称" id="schedule-name">
          <Input id="schedule-name" name="name" defaultValue={editor.template?.name} maxLength={100} required />
        </Field>
        <Field label="任务说明" id="schedule-task">
          <Input.TextArea id="schedule-task" name="task" defaultValue={editor.template?.task} rows={3} maxLength={128} required />
        </Field>
        <div className="schedule-form-row">
          <Field label="执行频率" id="schedule-cadence">
            <select id="schedule-cadence" value={cadence} onChange={(event) => setCadence(event.target.value as Cadence)}>
              <option value="daily">每天</option><option value="weekly">每周</option><option value="cron">Cron 表达式</option>
            </select>
          </Field>
          {cadence === 'weekly' && <Field label="执行日" id="schedule-weekday">
            <select id="schedule-weekday" name="weekday" defaultValue="1">
              {weekdays.map((day, index) => <option key={day} value={index}>{day}</option>)}
            </select>
          </Field>}
          {cadence !== 'cron' && <Field label="执行时间" id="schedule-time">
            <Input id="schedule-time" name="time" type="time" defaultValue="09:00" required />
          </Field>}
        </div>
        {cadence === 'cron' && <Field label="Cron 表达式" id="schedule-cron">
          <Input id="schedule-cron" name="cron" placeholder="0 9 * * 1" minLength={9} maxLength={128} required />
        </Field>}
        <Field label="时区" id="schedule-timezone">
          <Input id="schedule-timezone" name="timezone" defaultValue="Asia/Shanghai" maxLength={64} required />
        </Field>
        <label className="schedule-enabled"><input type="checkbox" name="enabled" defaultChecked />创建后启用</label>
        {error && <p className="schedule-form-error" role="alert">{error}</p>}
        <div className="modal-actions schedule-form-actions">
          <Button disabled={saving} onClick={() => setEditor(undefined)}>取消</Button>
          <Button type="primary" htmlType="submit" loading={saving}>创建任务</Button>
        </div>
      </form>}
    </Modal>
  </main>;
}
