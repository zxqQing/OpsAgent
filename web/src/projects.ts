export type ProjectSummary = { project_id: string; name: string };

export async function getProjects(signal: AbortSignal): Promise<ProjectSummary[]> {
  const response = await fetch('/api/projects', { signal });
  if (!response.ok) throw new Error('项目加载失败。');
  return response.json();
}
