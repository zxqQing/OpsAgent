import { Button, Input, Modal, Tabs } from 'antd';
import { ChevronRight, Folder, FolderOpen, Layers, Menu, Plus, Search } from 'lucide-react';
import { useEffect, useState } from 'react';
import CreateProjectDialog from './CreateProjectDialog';
import { environmentLabel, getProject, isDiscovering, projectStatus, type ArchiveProject, type ProjectDetail } from './projects';
import './project-archive.css';

type Profile = NonNullable<ProjectDetail['profile']>;
const sourceLabels = { local: '本地源码', git: 'Git 仓库' };
const issueLabels = { missing: '信息缺失', conflict: '结果冲突', blocked: '采集受阻', unreliable: '待核实', error: '采集错误', review: '审查' };

function ServiceTable({ services }: { services: Profile['services'] }) {
  const rows = Object.entries(services);
  if (!rows.length) return <p className="archive-message">暂无已发现的服务。</p>;
  return <div className="archive-table">
    <table>
      <thead><tr><th scope="col">服务名称</th><th scope="col">运行方式</th><th scope="col">日志来源</th></tr></thead>
      <tbody>{rows.map(([name, service]) => {
        const runtime = [
          ...(service.containers.length ? ['Docker'] : []),
          ...(service.processes ?? []).map(({ runtime }) => runtime || '进程'),
        ];
        const logs = service.containers.flatMap(({ logs }) => [
          ...(logs.docker_logs ? ['容器日志'] : []), ...(logs.files ?? []).map(({ path }) => path),
        ]);
        return <tr key={name}><th scope="row">{name}</th><td>{[...new Set(runtime)].join('、') || '—'}</td>
          <td>{[...new Set(logs)].join('、') || '—'}</td></tr>;
      })}</tbody>
    </table>
  </div>;
}

function ProfileOverview({ project, profile }: { project: ProjectDetail; profile: Profile }) {
  return <>
    <div className="archive-overview">
      <article><Layers aria-hidden="true" /><div><h3>运行环境</h3>
        <p>{profile.server.hostname} · {profile.server.os}</p>
        <p>{[environmentLabel(profile.server.environment_type), profile.server.architecture].filter(Boolean).join(' · ')}</p>
      </div></article>
      <article><Folder aria-hidden="true" /><div><h3>项目路径</h3><p>{profile.project_path || project.project_path || '未记录'}</p></div></article>
    </div>
    <h3 className="archive-section-title">已发现服务</h3>
    <ServiceTable services={profile.services} />
  </>;
}

function ProfileServices({ profile }: { profile: Profile }) {
  const sources = profile.source ? [profile.source] : Object.values(profile.sources ?? {});
  const services = Object.entries(profile.services).map(([name, service]) => ({
    name,
    sources: service.source && profile.source ? { [profile.source.kind]: service.source } : service.sources ?? {},
  }));
  return <>
    <ServiceTable services={profile.services} />
    {services.filter((service) => Object.keys(service.sources).length > 0)
      .map(({ name, sources }) => <article className="archive-record" key={name}>
        <h3>{name}</h3>
        {Object.entries(sources).map(([kind, source]) => <div key={kind}>
          <h4>{sourceLabels[kind as keyof typeof sourceLabels]}</h4>
          {Object.entries(source.modules).map(([path, entry]) => <p key={path}>{path} · {entry}</p>)}
          {!!source.declared_dependencies?.length && <p>声明依赖 · {source.declared_dependencies.join('、')}</p>}
        </div>)}
      </article>)}
    {sources.length > 0 && <><h3 className="archive-section-title">源码发现</h3>
      {sources.map((source) => <article className="archive-record" key={source.kind}>
        <h3>{sourceLabels[source.kind]} {source.status && <span>{source.status === 'FAILED' ? '发现失败' : '已扫描'}</span>}</h3>
        <p>{source.location}{source.commit && <> · <code title={source.commit}>{source.commit.slice(0, 12)}</code></>}</p>
        <ul>{source.service_modules?.map((module) => <li key={`${module.service_name}:${module.module_path}`}>
          {module.service_name} · {module.module_path}
        </li>)}</ul>
      </article>)}
    </>}
  </>;
}

function ProfileMiddleware({ middleware }: { middleware: Profile['middleware'] }) {
  const rows = Object.entries(middleware);
  if (!rows.length) return <p className="archive-message">暂无已发现的中间件。</p>;
  return <div className="archive-table"><table>
    <thead><tr><th scope="col">中间件</th><th scope="col">访问地址 / 容器</th><th scope="col">只读查询</th></tr></thead>
    <tbody>{rows.map(([name, item]) => <tr key={name}><th scope="row">{name}</th>
      <td>{[item.endpoint, ...item.containers.map(({ name }) => name)].filter(Boolean).join('、') || '—'}</td>
      <td>{item.accessible == null ? '未验证' : item.accessible ? '可用' : '不可用'}</td>
    </tr>)}</tbody>
  </table></div>;
}

function ProfileIssues({ profile }: { profile: Profile }) {
  if (!profile.issues.length && !profile.notes.length) return <p className="archive-message">暂无发现问题。</p>;
  return <>
    {profile.issues.map((issue, index) => <article className="archive-record" key={index}>
      <h3>{issue.item} <span>{issueLabels[issue.kind as keyof typeof issueLabels] ?? issue.kind}</span></h3>
      {issue.target_id && <p>{issue.target_id}</p>}<p>{issue.reason}</p>
    </article>)}
    {profile.notes.length > 0 && <ul className="archive-notes">{profile.notes.map((note) => <li key={note}>{note}</li>)}</ul>}
  </>;
}

function ArchiveDetail({ project }: { project: ArchiveProject }) {
  const [detail, setDetail] = useState<ProjectDetail>();
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [jsonOpen, setJsonOpen] = useState(false);
  const { project_id, status } = project;

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function refresh() {
      try {
        const data = await getProject(project_id, controller.signal);
        if (controller.signal.aborted) return;
        setDetail(data);
        setError('');
        if (isDiscovering(data.status)) timer = window.setTimeout(refresh, 2500);
      } catch (failure) {
        if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : '档案加载失败。');
      }
    }
    void refresh();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [project_id, status, retry]);

  const profile = detail?.profile;
  const currentStatus = detail?.status ?? status;
  return <section className="archive-detail" aria-labelledby="archive-project-title" tabIndex={0}>
    <header className="archive-detail-header">
      <div><div className="archive-title-row">
        <h2 id="archive-project-title">{project.name}</h2>
        <span className="archive-status" data-status={currentStatus}>{projectStatus[currentStatus]}</span>
      </div>
        {profile && <p>项目发现工作流 · 采集于 {profile.collected_on}</p>}
      </div>
      {profile && <Button onClick={() => setJsonOpen(true)}>查看 JSON</Button>}
    </header>
    {error && <p className="archive-message" role="alert">{error} <button className="text-button" onClick={() => setRetry(retry + 1)}>重试</button></p>}
    {profile && detail ? <>
      <Tabs items={[
        { key: 'overview', label: '概览', children: <ProfileOverview project={detail} profile={profile} /> },
        { key: 'services', label: '服务', children: <ProfileServices profile={profile} /> },
        { key: 'middleware', label: '中间件', children: <ProfileMiddleware middleware={profile.middleware} /> },
        { key: 'issues', label: '发现问题', children: <ProfileIssues profile={profile} /> },
      ]} />
      <Modal open={jsonOpen} title="档案 JSON" footer={null} width={820} onCancel={() => setJsonOpen(false)}>
        <pre className="archive-json">{JSON.stringify(profile, null, 2)}</pre>
      </Modal>
    </> : !error && <p className="archive-message" role="status">
      {!detail ? '正在加载档案…' : isDiscovering(currentStatus) ? '项目发现工作流正在生成档案…'
        : currentStatus === 'FAILED' ? '项目发现失败，未生成档案。' : '暂无项目档案。'}
    </p>}
  </section>;
}

export default function ProjectArchivePage({ projects, initialProject, listState, onOpenSidebar, onCreated, onRetry }: {
  projects: ArchiveProject[];
  initialProject: string;
  listState: 'loading' | 'ready' | 'error';
  onOpenSidebar: () => void;
  onCreated: (project: ArchiveProject) => void;
  onRetry: () => void;
}) {
  const [search, setSearch] = useState('');
  const [selected, setSelected] = useState(initialProject);
  const [creating, setCreating] = useState(false);
  const term = search.trim().toLocaleLowerCase();
  const rows = projects.filter(({ name }) => name.toLocaleLowerCase().includes(term));
  const project = rows.find(({ project_id }) => project_id === selected) ?? rows[0];

  return <main className="main project-archive-page">
    <header className="archive-header">
      <div className="archive-heading"><button type="button" className="icon-button mobile-menu" aria-label="打开侧栏"
        onClick={onOpenSidebar}><Menu size={22} /></button><h1>项目档案</h1></div>
      <div className="archive-actions">
        <Input prefix={<Search size={18} />} aria-label="搜索项目" placeholder="搜索项目" value={search}
          onChange={(event) => setSearch(event.target.value)} allowClear />
        <Button type="primary" icon={<Plus size={19} />} onClick={() => setCreating(true)}>创建项目</Button>
      </div>
    </header>
    <div className="archive-content">
      <section className="archive-project-list" aria-labelledby="archive-list-title" tabIndex={0}>
        <h2 id="archive-list-title">项目列表</h2>
        {listState === 'error' && <p className="archive-message" role="alert">项目加载失败。 <button className="text-button" onClick={onRetry}>重试</button></p>}
        {rows.length === 0 && listState !== 'error' && <p className="archive-message" role="status">
          {listState === 'loading' ? '正在加载项目…' : term ? '没有匹配的项目。' : '暂无项目。'}
        </p>}
        <ul>{rows.map((item) => {
          const current = item.project_id === project?.project_id;
          return <li key={item.project_id}><button type="button" aria-current={current ? 'true' : undefined}
            className="archive-project-row" onClick={() => setSelected(item.project_id)}>
            {current ? <FolderOpen size={24} /> : <Folder size={24} />}
            <span><strong>{item.name}</strong><small>{environmentLabel(item.environment_type)} · {projectStatus[item.status]}</small></span>
            <ChevronRight size={18} />
          </button></li>;
        })}</ul>
      </section>
      {project && <ArchiveDetail key={project.project_id} project={project} />}
    </div>
    {creating && <CreateProjectDialog onClose={() => setCreating(false)} onCreated={(created) => {
      onCreated(created);
      setSelected(created.project_id);
      setSearch('');
      setCreating(false);
    }} />}
  </main>;
}
