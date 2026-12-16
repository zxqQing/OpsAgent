export type ProjectSummary = { project_id: string; name: string };
export type ProjectStatus = 'PENDING' | 'RUNNING' | 'WAITING_CONFIRMATION' | 'COMPLETED' | 'PARTIAL' | 'FAILED';
export type ArchiveProject = ProjectSummary & { environment_type: 'LOCAL' | 'SSH'; status: ProjectStatus };
type Container = {
  name: string;
  image: string;
  status: string;
  logs: { docker_logs?: boolean | null; files?: { path: string }[] | null };
};
type Workload = { containers: Container[]; endpoint?: string; compose_file?: string; config_paths: string[] };
type SourceKind = 'local' | 'git';
type ServiceSource = { modules: Record<string, string>; declared_dependencies?: string[] };
type Service = Workload & {
  processes?: { pid: number; runtime?: string; port?: number }[];
  source?: ServiceSource;
  sources?: Partial<Record<SourceKind, ServiceSource>>;
};
type SourceOrigin = {
  kind: SourceKind;
  location: string;
  commit?: string;
  status?: 'COMPLETED' | 'FAILED';
  service_modules?: { service_name: string; module_path: string }[];
};
type ProjectProfile = {
  collected_on: string;
  project_path?: string;
  server: { hostname: string; os: string; architecture?: string; environment_type: ArchiveProject['environment_type'] };
  services: Record<string, Service>;
  middleware: Record<string, Workload & { accessible?: boolean | null }>;
  source?: SourceOrigin;
  sources?: Partial<Record<SourceKind, SourceOrigin>>;
  issues: { kind: string; item: string; reason: string; target_id?: string }[];
  notes: string[];
};
export type ProjectDetail = ArchiveProject & { project_path?: string; profile?: ProjectProfile };
type Connection = { host: string; port: number; username: string } & (
  { auth_type: 'PASSWORD'; password: string } |
  { auth_type: 'KEY'; private_key: string } |
  { auth_type: 'KEY'; private_key_path: string }
);
export type CreateProjectRequest = {
  name: string;
  environment_type: ArchiveProject['environment_type'];
  project_path?: string;
  connection?: Connection;
  source_config?: {
    local?: { local_path: string; subdir?: string };
    git?: { git_url: string; ref?: string; subdir?: string; git_token?: string };
  };
};

export const projectStatus: Record<ProjectStatus, string> = {
  PENDING: '待生成', RUNNING: '生成中', WAITING_CONFIRMATION: '待确认',
  COMPLETED: '已生成', PARTIAL: '部分生成', FAILED: '生成失败',
};

export const environmentLabel = (type: ArchiveProject['environment_type']) => type === 'LOCAL' ? '本地' : 'SSH';
export const isDiscovering = (status: ProjectStatus) => status === 'PENDING' || status === 'RUNNING';

export async function getProjects(signal: AbortSignal): Promise<ArchiveProject[]> {
  const response = await fetch('/api/projects', { signal, cache: 'no-store' });
  if (!response.ok) throw new Error('项目加载失败。');
  return response.json();
}

export async function getProject(id: string, signal: AbortSignal): Promise<ProjectDetail> {
  const response = await fetch(`/api/projects/${encodeURIComponent(id)}`, { signal, cache: 'no-store' });
  if (response.status === 409) throw new Error('档案格式与当前版本不匹配，请重新创建项目。');
  if (!response.ok) throw new Error(response.status === 404 ? '项目不存在。' : '档案加载失败。');
  return response.json();
}

export async function createProject(request: CreateProjectRequest): Promise<ArchiveProject> {
  const response = await fetch('/api/projects', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(request),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const validation = Array.isArray(body?.detail)
      ? body.detail.find((item: { msg?: unknown }) => typeof item?.msg === 'string')
      : undefined;
    throw new Error(validation?.msg.replace(/^Value error, /, '') || '创建项目失败，请重试。');
  }
  const { project_id, status } = await response.json();
  return { project_id, status, name: request.name, environment_type: request.environment_type };
}
