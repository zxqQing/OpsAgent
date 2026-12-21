import { Button, Dropdown, Input, Modal, type MenuProps } from 'antd';
import {
  ArrowUp, CalendarClock, Check, ChevronDown, ChevronLeft, ChevronRight, Circle, CornerDownRight, Ellipsis,
  FileInput, FileText, Folder, FolderOpen, Layers, LoaderCircle, Menu, Plus, Settings, Shield, Square, TriangleAlert, X,
} from 'lucide-react';
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import opsAgentAvatar from './assets/opsagent-avatar.png';
import AskUserPanel from './AskUserPanel';
import SchedulesPage from './SchedulesPage';
import ProjectArchivePage from './ProjectArchivePage';
import { getProjects, isDiscovering, type ArchiveProject } from './projects';
import {
  ChatError, answerAskUser, applyEvent, confirmTool, dismissApproval, expireApprovals, failReply, getRecentSessions, getSession, getSessionList,
  restoreReply, steerChat, stopChat, streamChat, subscribeChat, waitForApproval,
  type ChatSession, type DataContent, type Reply, type ReplyStream, type SessionSummary, type ToolStep,
} from './chat';

type Session = { id: string; projectId: string; title: string; replies: Reply[] };
type SessionList = 'project' | 'recent';
type ApprovalReview = { toolKeys: ReadonlySet<string>; focus: () => void };
const selectionKey = 'opsagent.session-selection';
const recentSessionLimit = 5;

function sessionKey({ project_id, session_id }: ChatSession) {
  return JSON.stringify([project_id, session_id]);
}

function mergeSessionSummaries(current: SessionSummary[], incoming: SessionSummary[]) {
  const byKey = new Map(current.map((item) => [sessionKey(item), item]));
  for (const item of incoming) {
    const key = sessionKey(item);
    const previous = byKey.get(key);
    if (!previous || Date.parse(item.updated_at) >= Date.parse(previous.updated_at)) byKey.set(key, item);
  }
  return [...byKey.values()].sort((left, right) => Date.parse(right.updated_at) - Date.parse(left.updated_at));
}

function readSelection(): { projectId: string; sessionId?: string; sessionList: SessionList } {
  try {
    const value = JSON.parse(localStorage.getItem(selectionKey) || '{}');
    return {
      projectId: typeof value.projectId === 'string' ? value.projectId : '',
      sessionId: typeof value.sessionId === 'string' ? value.sessionId : undefined,
      sessionList: value.sessionList === 'recent' ? 'recent' : 'project',
    };
  } catch {
    return { projectId: '', sessionList: 'project' };
  }
}

const quickDiagnostics = [
  { title: '排查系统告警', description: '快速定位服务器告警根因', Icon: TriangleAlert, prompt: '请帮我排查系统告警。告警内容、涉及的服务和发生时间：' },
  { title: '分析运行日志', description: '解析日志，定位异常', Icon: FileText, prompt: '请帮我分析运行日志，定位异常原因。涉及的服务和日志片段：' },
  { title: '协助部署调试', description: '获取部署与调试步骤', Icon: Layers, prompt: '请帮我梳理部署和调试步骤。应用名称、部署环境和遇到的问题：' },
];

const toolStatus: Record<ToolStep['status'], string> = {
  queued: '等待执行', waiting: '待审核', awaiting_answer: '等待回答', allowed: '已允许', running: '执行中',
  done: '已完成', denied: '已拒绝', failed: '执行未完成', interrupted: '已停止',
};

function formatInput(value: unknown) {
  return typeof value === 'string' ? value : JSON.stringify(value, null, 2);
}

function MessageMarkdown({ text }: { text: string }) {
  return <div className="markdown"><ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml components={{ img: () => null }}>{text}</ReactMarkdown></div>;
}

function DataOutput({ content }: { content: DataContent }) {
  const [open, setOpen] = useState(false);
  const { name, mediaType, base64, url } = content;
  const image = /^image\/(png|jpeg|gif|webp)$/.test(mediaType) && base64;
  let text = url || base64;
  if (open && base64 && /^(text\/|application\/json$)/.test(mediaType)) {
    try {
      text = new TextDecoder().decode(Uint8Array.from(atob(base64), (character) => character.charCodeAt(0)));
    } catch {
      // A streamed data block may still have an incomplete base64 chunk.
    }
  }
  return <details className="tool-details" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>{name || '数据块'}{mediaType && <span className="detail-type">{mediaType}</span>}</summary>
    {open && (image
      ? <img className="data-preview" alt={name || '数据块预览'} src={`data:${mediaType};base64,${base64}`} />
      : text ? <pre className="output-text" tabIndex={0}>{text}</pre> : null)}
  </details>;
}

function Progress({ tools, live, collapseKey, review }: {
  tools: ToolStep[];
  live: boolean;
  collapseKey?: string;
  review?: ApprovalReview;
}) {
  const [expanded, setExpanded] = useState<{ open: boolean; collapseKey?: string }>();
  const manual = expanded?.collapseKey === collapseKey ? expanded?.open : undefined;
  const open = manual ?? (collapseKey === undefined && (live || tools.some((tool) => tool.status === 'failed')));
  const canReview = (tool: ToolStep) => tool.status === 'waiting' && review?.toolKeys.has(tool.key);
  return <section className="progress">
    <button className="progress-toggle" type="button" aria-expanded={open} onClick={() => setExpanded({ open: !open, collapseKey })}>
      <ChevronDown size={17} className={open ? '' : 'chevron-closed'} /> 排查进度 <span className="progress-count">{tools.length} 项</span>
    </button>
    {open && <ol className="timeline">
      {tools.map((tool) => {
        const completed = tool.status === 'done';
        const running = tool.status === 'running';
        const blocked = tool.status === 'denied' || tool.status === 'failed' || tool.status === 'interrupted';
        return <li key={tool.key} className={`timeline-step ${tool.status}`}>
          <span className="step-marker" aria-hidden="true">
            {completed ? <Check size={13} /> : running ? <LoaderCircle size={16} className="spin" /> : blocked ? <X size={13} /> : <Circle size={17} />}
          </span>
          <div className="step-content">
            <span className="tool-name">{tool.name}</span>
            <span className="step-state">
              {running && tool.backgroundTaskId ? '后台运行中' : toolStatus[tool.status]}
            </span>
            {tool.confirmed === true && tool.status !== 'allowed' && <span className="step-state">审核已允许</span>}
            {canReview(tool) && <button type="button" className="text-button" onClick={review?.focus}>查看审核</button>}
            {tool.input !== undefined && tool.status !== 'waiting' && <details className="tool-details">
              <summary>工具参数</summary><pre>{formatInput(tool.input)}</pre>
            </details>}
            {tool.output && <details className="tool-details" open={tool.status === 'failed'}>
              <summary>执行结果</summary><pre className="output-text" tabIndex={0}>{tool.output}</pre>
            </details>}
            {tool.dataOutputs?.map((output) => <DataOutput key={output.key} content={output} />)}
          </div>
        </li>;
      })}
    </ol>}
    {!open && tools.some(canReview) && <button type="button" className="text-button collapsed-review" onClick={review?.focus}>查看审核</button>}
  </section>;
}

function ReplyView({ reply, review }: { reply: Reply; review?: ApprovalReview }) {
  const live = reply.status === 'streaming' || reply.status === 'waiting';
  const done = reply.status === 'done';
  const latestText = reply.blocks.filter((block) => block.kind === 'text' && block.text.trim()).at(-1);
  const latestTextIndex = latestText ? reply.blocks.indexOf(latestText) : -1;
  // 流式回复结束前，前端还无法确认哪一段正文是最终输出。
  const answerStart = done && latestTextIndex > 0 ? latestTextIndex : 0;
  const previous = reply.blocks.slice(0, answerStart);
  const previousSteps = previous.filter((block) => block.kind !== 'steering');
  const renderBlock = (block: Reply['blocks'][number], index: number) => {
    const detailKey = done ? `done:${block.key}` : block.key;
    switch (block.kind) {
      case 'text':
        return block.text.trim() && <MessageMarkdown key={block.key} text={block.text} />;
      case 'thinking': {
        const thinking = live && !block.complete;
        return <details key={detailKey} className="thinking-block">
          <summary>{thinking ? '思考中' : '思考'}</summary>
          {block.text && <div className="thinking-content" role="region" aria-label="思考内容" tabIndex={0}>
            <MessageMarkdown text={block.text} />
          </div>}
        </details>;
      }
      case 'data':
        return <DataOutput key={detailKey} content={block.content} />;
      case 'steering':
        return <div key={block.key} className="steering-message">
          <span><CornerDownRight size={14} />补充信息</span>
          <p>{block.text}</p>
        </div>;
      case 'hint':
        return <details key={detailKey} className="tool-details hint-block">
          <summary>提示{block.source && <span className="detail-type">{block.source}</span>}</summary>
          <pre className="output-text" tabIndex={0}>{formatInput(block.content)}</pre>
        </details>;
      case 'progress':
        return <Progress key={block.key} tools={block.tools} live={live}
          collapseKey={done ? 'done' : index < latestTextIndex ? latestText?.key : undefined}
          review={review} />;
    }
  };

  return <article className="turn">
    <div className="question">{reply.question}</div>
    <div className="assistant">
      <img className="assistant-mark" src={opsAgentAvatar} alt="" />
      <div className="reply-body">
        <div className="assistant-name">OpsAgent</div>
        {previousSteps.some((block) => block.kind !== 'text' || block.text.trim()) && <details className="diagnostic-history">
          <summary>排查过程</summary>
          <div className="diagnostic-history-content">{previousSteps.map(renderBlock)}</div>
        </details>}
        {previous.filter((block) => block.kind === 'steering').map(renderBlock)}
        {reply.blocks.slice(answerStart).map((block, index) => renderBlock(block, answerStart + index))}
        {reply.status === 'streaming' && <div className="reply-status" role="status"><LoaderCircle size={15} className="spin" />{reply.blocks.length ? '正在诊断' : '正在连接诊断服务'}</div>}
        {reply.status === 'interrupted' && <p className="reply-status" role="status">本轮诊断已停止。</p>}
        {reply.status === 'done' && !reply.blocks.some((block) => block.kind !== 'text' || block.text) && <p className="reply-status">本轮诊断已结束。</p>}
        {reply.error && <div className="reply-error" role="alert">{reply.error}</div>}
      </div>
    </div>
  </article>;
}

export default function App() {
  const [initial] = useState(readSelection);
  const [sessions, setSessions] = useState<Session[]>([]);
  const [summaries, setSummaries] = useState<SessionSummary[]>([]);
  const [recentSummaries, setRecentSummaries] = useState<SessionSummary[]>([]);
  const [activeId, setActiveId] = useState(initial.sessionId);
  const [activeList, setActiveList] = useState(initial.sessionList);
  const [projectId, setProjectId] = useState(initial.projectId);
  const [projects, setProjects] = useState<ArchiveProject[]>([]);
  const [projectListState, setProjectListState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [projectListRetry, setProjectListRetry] = useState(0);
  const [projectExpanded, setProjectExpanded] = useState(true);
  const [composerProjectOpen, setComposerProjectOpen] = useState(false);
  const [listLoading, setListLoading] = useState(Boolean(initial.projectId));
  const [listError, setListError] = useState(false);
  const [listRetry, setListRetry] = useState(0);
  const [recentListState, setRecentListState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [recentListRetry, setRecentListRetry] = useState(0);
  const [detailLoading, setDetailLoading] = useState(Boolean(initial.projectId && initial.sessionId));
  const [detailError, setDetailError] = useState<string>();
  const [projectInput, setProjectInput] = useState('');
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [draft, setDraft] = useState('');
  const [steeringError, setSteeringError] = useState<string>();
  const [sendingSupplement, setSendingSupplement] = useState<string>();
  const [collapsed, setCollapsed] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [view, setView] = useState<'chat' | 'archive' | 'schedules'>('chat');
  const [busy, setBusy] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string>();
  const running = useRef<AbortController | null>(null);
  const stopRequest = useRef<AbortController | null>(null);
  const steeringRequest = useRef<AbortController | null>(null);
  const detailRequest = useRef<AbortController | null>(null);
  const sessionListRequest = useRef<AbortController | null>(null);
  const confirmingApproval = useRef<string | undefined>(undefined);
  const approvalHeading = useRef<HTMLHeadingElement>(null);
  const viewport = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const stickToEnd = useRef(true);

  const session = sessions.find((item) => item.id === activeId && item.projectId === projectId);
  const isSelectedSession = (item: ChatSession) => item.project_id === projectId && item.session_id === activeId;
  const projectSelection = summaries.find(isSelectedSession);
  const recentSelection = recentSummaries.find(isSelectedSession);
  const selectedSummary = projectSelection ?? recentSelection;
  const projectSessions = !projectSelection && recentSelection ? [recentSelection, ...summaries] : summaries;
  const recentSessions = !recentSelection && projectSelection ? [...recentSummaries, projectSelection] : recentSummaries;
  const latest = session?.replies.at(-1);
  const approvals = detailLoading || detailError || latest?.turnEnded ? undefined : latest?.approvals;
  const approval = approvals?.[0];
  const nextApprovalExpiry = approvals?.reduce((earliest, { expiresAt }) => Math.min(earliest, expiresAt ?? Infinity), Infinity);
  const latestReplyId = latest?.id;
  const askPrompt = detailLoading || detailError ? undefined : latest?.askPrompt;
  const currentProject = session?.projectId || projectId;
  const selectedProject = projects.find((project) => project.project_id === currentProject);
  const projectLabel = selectedProject?.name || currentProject;
  const projectRows = currentProject && !selectedProject
    ? [{ project_id: currentProject, name: currentProject }, ...projects]
    : projects;
  const steeringReplyId = busy && !latest?.turnEnded ? latest?.steeringReplyId : undefined;
  const steeringOutbox = latest?.pendingSupplements ?? [];
  const sendingText = latest?.turnEnded ? undefined : sendingSupplement;
  const hasDraft = draft.trim().length > 0;
  const showStop = busy && (!hasDraft || stopping);
  const canStop = Boolean(busy && latest?.turnId && !latest.turnEnded && !stopping);
  const canSubmit = Boolean(!stopping && !askPrompt && hasDraft && !sendingSupplement && !detailLoading
    && !(activeId && (!session || detailError)) && (busy ? steeringReplyId : !approval));

  useEffect(() => {
    if (!activeId || !latestReplyId || nextApprovalExpiry === undefined || !Number.isFinite(nextApprovalExpiry)) return;
    const target = { project_id: projectId, session_id: activeId };
    const timer = window.setTimeout(() => {
      updateReply(target, latestReplyId, (reply) => expireApprovals(reply, Date.now()));
    }, Math.max(0, nextApprovalExpiry - Date.now()));
    return () => window.clearTimeout(timer);
  }, [activeId, projectId, latestReplyId, nextApprovalExpiry]);

  useEffect(() => {
    if (initial.projectId && initial.sessionId) void loadSession(initial.projectId, initial.sessionId);
    return () => {
      detailRequest.current?.abort();
      running.current?.abort();
      running.current = null;
      stopRequest.current?.abort();
      stopRequest.current = null;
      steeringRequest.current?.abort();
      steeringRequest.current = null;
    };
  }, [initial]);

  useEffect(() => {
    try {
      localStorage.setItem(selectionKey, JSON.stringify({ projectId, sessionId: activeId, sessionList: activeList }));
    } catch {
      // The current page remains usable when browser storage is unavailable.
    }
  }, [projectId, activeId, activeList]);

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function load() {
      try {
        const items = await getProjects(controller.signal);
        if (controller.signal.aborted) return;
        setProjects(items);
        setProjectListState('ready');
        if (view === 'archive' && items.some(({ status }) => isDiscovering(status))) {
          timer = window.setTimeout(load, 2500);
        }
      } catch {
        if (!controller.signal.aborted) setProjectListState('error');
      }
    }
    void load();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [projectListRetry, view]);

  useEffect(() => {
    if (!projectId) return;
    const controller = new AbortController();
    sessionListRequest.current = controller;
    setListLoading(true);
    setListError(false);
    void getSessionList(projectId, controller.signal).then((items) => {
      if (controller.signal.aborted) return;
      setSummaries((current) => mergeSessionSummaries(current, items));
    }).catch(() => {
      if (!controller.signal.aborted) setListError(true);
    }).finally(() => {
      if (!controller.signal.aborted) setListLoading(false);
    });
    return () => {
      controller.abort();
      if (sessionListRequest.current === controller) sessionListRequest.current = null;
    };
  }, [projectId, listRetry]);

  useEffect(() => {
    const controller = new AbortController();
    setRecentListState('loading');
    void getRecentSessions(controller.signal).then((items) => {
      if (controller.signal.aborted) return;
      setRecentSummaries((current) => mergeSessionSummaries(current, items).slice(0, recentSessionLimit));
      setRecentListState('ready');
    }).catch(() => {
      if (!controller.signal.aborted) setRecentListState('error');
    });
    return () => controller.abort();
  }, [recentListRetry]);

  useLayoutEffect(() => {
    if (view === 'chat' && stickToEnd.current && viewport.current) {
      viewport.current.scrollTop = activeId ? viewport.current.scrollHeight : 0;
    }
  }, [activeId, session, sendingSupplement, view, steeringOutbox.length]);

  function updateReply(session: ChatSession, replyId: string, update: (reply: Reply) => Reply) {
    setSessions((items) => items.map((item) => item.id === session.session_id && item.projectId === session.project_id
      ? { ...item, replies: item.replies.map((reply) => reply.id === replyId ? update(reply) : reply) }
      : item));
  }

  async function observe(session: ChatSession, replyId: string, stream: ReplyStream) {
    if (running.current) return;
    const controller = new AbortController();
    running.current = controller;
    setBusy(true);
    const update = (fn: (reply: Reply) => Reply) => updateReply(session, replyId, fn);
    try {
      await stream(
        (event) => update((reply) => applyEvent(reply, event)),
        (pending) => update((reply) => waitForApproval(reply, pending)),
        controller.signal,
      );
      if (controller.signal.aborted) return;
      update((reply) => {
        if (reply.status === 'interrupted') return reply;
        if (reply.finishReason && reply.finishReason !== 'completed') {
          const error = reply.finishReason === 'exceed_max_iters' ? '诊断达到步骤上限，已保留收到的内容。' : '诊断未完成，已保留收到的内容。';
          return failReply(reply, error);
        }
        return { ...reply, status: 'done', approvals: undefined };
      });
    } catch (error) {
      if (controller.signal.aborted) return;
      update((reply) => failReply(reply, error instanceof Error ? error.message : '诊断失败。'));
    } finally {
      if (running.current === controller) {
        running.current = null;
        stopRequest.current?.abort();
        stopRequest.current = null;
        confirmingApproval.current = undefined;
        setBusy(false);
        setStopping(false);
        setStopError(undefined);
      }
    }
  }

  async function loadSession(project: string, id: string) {
    detailRequest.current?.abort();
    const controller = new AbortController();
    detailRequest.current = controller;
    setDetailLoading(true);
    setDetailError(undefined);
    const target = { project_id: project, session_id: id };
    try {
      const detail = await getSession(target, controller.signal);
      if (controller.signal.aborted) return;
      setSessions((items) => {
        const cached = items.find((item) => item.id === id && item.projectId === project);
        const loaded = {
          id, projectId: project, title: detail.title,
          replies: detail.turns.map((turn) => restoreReply(turn, turn.id === detail.active_turn_id, cached?.replies.at(-1))),
        };
        return [...items.filter((item) => item !== cached), loaded];
      });
      if (detail.active_turn_id) {
        void observe(target, detail.active_turn_id, (onEvent, onApproval, signal) =>
          subscribeChat(target, detail.after, onEvent, onApproval, signal));
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        setDetailError(error instanceof Error ? error.message : '读取会话失败。');
      }
    } finally {
      if (detailRequest.current === controller) {
        detailRequest.current = null;
        if (!controller.signal.aborted) setDetailLoading(false);
      }
    }
  }

  function openSettings() {
    setProjectInput(currentProject);
    setDrawerOpen(false);
    setComposerProjectOpen(false);
    setSettingsOpen(true);
  }

  function selectSession(id?: string, project = projectId, list: SessionList = 'project') {
    setDrawerOpen(false);
    setActiveList(list);
    if (id || project !== projectId) setProjectExpanded(true);
    if (id && id === activeId && project === projectId && !detailError) return;
    detailRequest.current?.abort();
    detailRequest.current = null;
    running.current?.abort();
    running.current = null;
    stopRequest.current?.abort();
    stopRequest.current = null;
    steeringRequest.current?.abort();
    steeringRequest.current = null;
    confirmingApproval.current = undefined;
    setBusy(false);
    setStopping(false);
    setStopError(undefined);
    setDetailLoading(false);
    setDetailError(undefined);
    stickToEnd.current = true;
    setActiveId(id);
    setDraft('');
    setSteeringError(undefined);
    setSendingSupplement(undefined);
    if (project !== projectId) {
      sessionListRequest.current?.abort();
      setSessions([]);
      setSummaries([]);
      setListError(false);
      setListLoading(true);
      setProjectId(project);
    }
    if (id) void loadSession(project, id);
  }

  function selectProject(id: string) {
    setProjectExpanded(true);
    setComposerProjectOpen(false);
    if (projectId === id) {
      setDrawerOpen(false);
      return;
    }
    selectSession(undefined, id);
    if (!projectId) setDraft(draft);
  }

  function saveProject(event: FormEvent) {
    event.preventDefault();
    const value = projectInput.trim();
    if (!value) return;
    selectProject(value);
    setSettingsOpen(false);
  }

  async function submitSteering() {
    if (!session || !steeringReplyId || !latest) return;
    const controller = new AbortController();
    steeringRequest.current = controller;
    const target = { project_id: session.projectId, session_id: session.id };
    const text = draft.trim();
    setSendingSupplement(text);
    setSteeringError(undefined);
    try {
      const id = await steerChat(target, steeringReplyId, text, controller.signal);
      if (controller.signal.aborted) return;
      updateReply(target, latest.id, (reply) => {
        // Injection or the terminal event may arrive before the HTTP response.
        if (reply.turnEnded || reply.blocks.some((block) => block.kind === 'steering' && block.id === id)) return reply;
        return { ...reply, pendingSupplements: [...(reply.pendingSupplements ?? []), { id, text }] };
      });
      setDraft((current) => current === draft ? '' : current);
    } catch (error) {
      if (!controller.signal.aborted) setSteeringError(error instanceof Error ? error.message : '提交补充信息失败。');
    } finally {
      if (steeringRequest.current === controller) {
        steeringRequest.current = null;
        setSendingSupplement(undefined);
      }
    }
  }

  function submit() {
    if (!canSubmit || steeringRequest.current || stopRequest.current) return;
    if (running.current || busy) {
      void submitSteering();
      return;
    }
    const question = draft.trim();
    if (!currentProject) {
      setComposerProjectOpen(true);
      return;
    }
    const id = session?.id ?? crypto.randomUUID();
    const reply: Reply = { id: crypto.randomUUID(), question, blocks: [], status: 'streaming' };
    const characters = Array.from(question.replace(/\s+/g, ' '));
    const title = characters.slice(0, 22).join('') + (characters.length > 22 ? '…' : '');
    const target = { project_id: currentProject, session_id: id };
    const summary = { ...target, title: session?.title || title, updated_at: new Date().toISOString() };
    setSummaries((items) => mergeSessionSummaries(items, [summary]));
    setRecentSummaries((items) => mergeSessionSummaries(items, [summary]).slice(0, recentSessionLimit));
    setSessions((items) => session
      ? items.map((item) => item.id === id && item.projectId === currentProject
        ? { ...item, replies: [...item.replies, reply] } : item)
      : [{ id, projectId: currentProject, title, replies: [reply] }, ...items]);
    stickToEnd.current = true;
    setActiveId(id);
    setDraft('');
    setSteeringError(undefined);
    void observe(target, reply.id, (onEvent, onApproval, signal) =>
      streamChat(target, question, onEvent, onApproval, signal, (turnId) => {
        updateReply(target, reply.id, (current) => ({ ...current, turnId }));
      }));
  }

  async function stop() {
    if (!canStop || !session || !latest?.turnId || !running.current || stopRequest.current) return;
    const controller = new AbortController();
    stopRequest.current = controller;
    setStopping(true);
    setStopError(undefined);
    try {
      await stopChat({ project_id: session.projectId, session_id: session.id }, latest.turnId, controller.signal);
    } catch (error) {
      if (stopRequest.current === controller) {
        stopRequest.current = null;
        setStopping(false);
        setStopError(error instanceof Error ? error.message : '停止请求失败，请重试。');
      }
    }
  }

  async function confirm(confirmed: boolean) {
    const controller = running.current;
    if (!session || !latest || !approval || !controller || stopRequest.current
      || approval.submitting || confirmingApproval.current === approval.id) return;
    const target = { project_id: session.projectId, session_id: session.id };
    confirmingApproval.current = approval.id;

    const updateApproval = (submitting: boolean, error?: string) => {
      updateReply(target, latest.id, (reply) => ({
        ...reply,
        approvals: reply.approvals?.map((item) => item.id === approval.id ? { ...item, submitting, error } : item),
      }));
    };

    updateApproval(true);
    try {
      await confirmTool(target, approval.id, confirmed, controller.signal);
    } catch (error) {
      if (!controller.signal.aborted) {
        if (error instanceof ChatError && error.status === 409) {
          updateReply(target, latest.id, (reply) => dismissApproval(reply, approval.id));
        } else {
          updateApproval(false, error instanceof Error ? error.message : '审核提交失败。');
        }
      }
    } finally {
      if (confirmingApproval.current === approval.id) confirmingApproval.current = undefined;
    }
  }

  const projectMenu: MenuProps = {
    items: [
      ...projectRows.map((project) => ({
        key: `project:${project.project_id}`,
        label: <span className="project-menu-name" title={project.name}>{project.name}</span>,
        icon: <Folder size={16} />,
        onClick: () => selectProject(project.project_id),
      })),
      ...(projectListState === 'error' ? [{
        key: 'retry', label: '重试加载项目', onClick: () => setProjectListRetry((attempt) => attempt + 1),
      }] : []),
      ...(projectListState === 'loading' ? [{ key: 'loading', label: '正在加载项目…', disabled: true }] : []),
      { key: 'manual', label: '输入已有项目 ID', onClick: openSettings },
    ],
    selectedKeys: currentProject ? [`project:${currentProject}`] : [],
    style: { maxHeight: 'min(360px, 55dvh)', maxWidth: 'min(360px, 90vw)', overflow: 'auto' },
  };

  function renderSession(item: SessionSummary, list: SessionList) {
    const active = view === 'chat' && list === activeList && isSelectedSession(item);
    return <button key={sessionKey(item)} type="button" className={`session${active ? ' active' : ''}`}
      aria-current={active ? 'true' : undefined} onClick={() => {
        setView('chat');
        selectSession(item.session_id, item.project_id, list);
      }} title={item.title}>
      {item.title}
    </button>;
  }

  return <div className={`workspace${collapsed ? ' rail-collapsed' : ''}${view === 'archive' ? ' is-project-archive' : ''}`}>
    {drawerOpen && <button className="drawer-backdrop" type="button" aria-label="关闭侧栏" onClick={() => setDrawerOpen(false)} />}
    <aside className={`sidebar${drawerOpen ? ' is-open' : ''}`}>
      <div className="brand-row">
        <div className="brand"><img className="brand-mark" src={opsAgentAvatar} alt="" /><span className="rail-label">OpsAgent</span></div>
        <button type="button" className="icon-button rail-toggle" aria-label={collapsed ? '展开侧栏' : '收起侧栏'}
          aria-expanded={!collapsed} onClick={() => setCollapsed((value) => !value)}>
          {collapsed ? <img className="brand-mark" src={opsAgentAvatar} alt="" /> : <ChevronLeft size={19} aria-hidden="true" />}
        </button>
        <button type="button" className="icon-button mobile-close" aria-label="关闭侧栏" onClick={() => setDrawerOpen(false)}><X size={20} /></button>
      </div>
      <button type="button" className="new-chat" onClick={() => {
        setView('chat');
        selectSession();
        requestAnimationFrame(() => composer.current?.focus());
      }} aria-label="新聊天" title="新聊天">
        <Plus size={20} /><span className="rail-label">新聊天</span>
      </button>
      <button className="nav-item schedule-nav" type="button" aria-label="定时任务" title="定时任务"
        aria-current={view === 'schedules' ? 'page' : undefined} onClick={() => {
          setComposerProjectOpen(false);
          setDrawerOpen(false);
          setView('schedules');
        }}>
        <CalendarClock size={19} aria-hidden="true" /><span className="rail-label">定时任务</span>
      </button>
      <button className="nav-item project-archive" type="button" aria-label="项目档案" title="项目档案"
        aria-current={view === 'archive' ? 'page' : undefined} onClick={() => {
          setComposerProjectOpen(false);
          setDrawerOpen(false);
          setView('archive');
        }}>
        <FileText size={19} /><span className="rail-label">项目档案</span>
      </button>
      <div className="sidebar-scroll rail-label">
        <section className="project-section" aria-labelledby="project-heading">
          <div className="sidebar-section-heading">
            <h2 id="project-heading">项目</h2>
            <button type="button" className="icon-button project-add" onClick={openSettings} title="输入项目 ID" aria-label="输入项目 ID"><Plus size={17} /></button>
          </div>
          {projectRows.map(({ project_id, name }) => {
            const selected = project_id === currentProject;
            const highlight = selected && !activeId;
            return <div key={project_id}>
              <div className={`project-row${highlight ? ' is-current' : ''}`}>
                <button className="project-row-name" type="button" aria-current={highlight ? 'true' : undefined}
                  title={name} onClick={() => { setView('chat'); selectProject(project_id); }}>
                  {selected && projectExpanded ? <FolderOpen size={18} /> : <Folder size={18} />}
                  <span>{name}</span>
                </button>
                {selected && <button className="project-disclosure" type="button"
                  aria-label={projectExpanded ? '收起项目会话' : '展开项目会话'} aria-expanded={projectExpanded}
                  onClick={() => setProjectExpanded((expanded) => !expanded)}>
                  {projectExpanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                </button>}
              </div>
              {selected && projectExpanded && <>
                {projectSessions.map((item) => renderSession(item, 'project'))}
                {listLoading && <p role="status">正在加载项目会话…</p>}
                {listError && <p role="alert">项目会话加载失败。<button className="text-button" type="button"
                  onClick={() => setListRetry((attempt) => attempt + 1)}>重试</button></p>}
              </>}
            </div>;
          })}
          {projectListState === 'loading' && <p role="status">正在加载项目…</p>}
          {projectListState === 'error' && <p role="alert">项目加载失败。<button className="text-button" type="button"
            onClick={() => setProjectListRetry((attempt) => attempt + 1)}>重试</button></p>}
          {projectListState === 'ready' && !projectRows.length && <p>暂无项目</p>}
        </section>
        <section className="recent" aria-labelledby="recent-heading">
          <div className="sidebar-section-heading"><h2 id="recent-heading">最近聊天</h2></div>
          {recentSessions.map((item) => renderSession(item, 'recent'))}
          {recentListState === 'loading' && <p role="status">正在加载会话…</p>}
          {recentListState === 'error' && <p role="alert">会话加载失败。<button className="text-button" type="button"
            onClick={() => setRecentListRetry((attempt) => attempt + 1)}>重试</button></p>}
          {!recentSessions.length && recentListState === 'ready' && <p>暂无会话</p>}
        </section>
      </div>
      <div className="sidebar-foot"><button type="button" className="nav-item" title="设置" aria-label="设置" onClick={openSettings}><Settings size={22} /><span className="rail-label">设置</span></button></div>
    </aside>

    {view === 'schedules' && <SchedulesPage projects={projectRows} currentProject={currentProject} onOpenSidebar={() => setDrawerOpen(true)} />}
    {view === 'archive' && <ProjectArchivePage projects={projects} listState={projectListState} initialProject={currentProject}
      onOpenSidebar={() => setDrawerOpen(true)} onRetry={() => setProjectListRetry((attempt) => attempt + 1)}
      onCreated={(project) => {
        setProjects((items) => [project, ...items.filter((item) => item.project_id !== project.project_id)]);
        setProjectListRetry((attempt) => attempt + 1);
      }} />}
    <main className={`main${activeId ? '' : ' is-empty'}`} hidden={view !== 'chat'}>
      <header className="topbar">
        <button type="button" className="icon-button mobile-menu" aria-label="打开侧栏" onClick={() => setDrawerOpen(true)}><Menu size={22} /></button>
        <Dropdown menu={projectMenu} trigger={['click']} placement="bottomLeft">
          <button type="button" className="project-button topbar-project" aria-haspopup="menu" aria-label={projectLabel ? `切换项目，当前项目 ${projectLabel}` : '选择项目'}
            title={projectLabel || '选择项目'}>
            <Folder size={22} /><span>{projectLabel || '选择项目'}</span><ChevronDown size={16} />
          </button>
        </Dropdown>
        <button type="button" className="icon-button topbar-settings" aria-label="项目设置" title="项目设置" onClick={openSettings}><Ellipsis size={23} /></button>
      </header>
      <div className="messages" ref={viewport} onScroll={(event) => {
        const element = event.currentTarget;
        stickToEnd.current = element.scrollHeight - element.scrollTop - element.clientHeight < 90;
      }}>
        {activeId ? <div className="conversation">
          <h1>{session?.title ?? selectedSummary?.title ?? '诊断会话'}</h1>
          {detailLoading ? <p className="reply-status" role="status"><LoaderCircle size={15} className="spin" />正在读取会话…</p>
            : detailError && activeId ? <p className="reply-error" role="alert">{detailError} <button className="text-button" onClick={() => void loadSession(projectId, activeId)}>重试</button></p>
            : session?.replies.map((reply) => <ReplyView key={reply.id} reply={reply}
              review={approval && reply.id === latestReplyId ? {
                toolKeys: new Set(approval.calls.map((call) => `${approval.replyId}:${call.id}`)),
                focus: () => approvalHeading.current?.focus(),
              } : undefined} />)}
        </div> : <div className="welcome">
          <div className="welcome-intro">
            <img className="assistant-mark welcome-avatar" src={opsAgentAvatar} alt="" />
            <h1>你好，我是 OpsAgent</h1>
            <p>描述故障现象，我会自动排查并给出处理建议。</p>
          </div>
          <div className="quick-diagnostics" aria-label="快捷诊断">
            {quickDiagnostics.map(({ title, description, Icon, prompt }) => <button key={title} className="quick-diagnostic"
              type="button" onClick={() => {
                setDraft(prompt);
                setSteeringError(undefined);
                composer.current?.focus();
              }}>
              <Icon aria-hidden="true" />
              <span><span className="quick-title">{title}</span><span className="quick-description">{description}</span></span>
            </button>)}
          </div>
        </div>}
      </div>
      <div className="composer-area">
        <div className="composer-dock">
          {(steeringOutbox.length > 0 || sendingText) && <ul className="steering-outbox" aria-label="待读取的补充信息">
            {steeringOutbox.map((item) => <li className="steering-item" key={item.id}>
                <CornerDownRight size={16} aria-hidden="true" />
                <div className="steering-item-content" role="status">
                  <p>{item.text}</p>
                  <span>{askPrompt ? '等待答复后读取' : approval ? '等待审核后读取' : busy ? '等待 Agent 读取' : '连接中断，等待确认'}</span>
                </div>
                <div className="steering-item-actions">
                  <button className="steering-action" type="button" title="复制到输入框" aria-label="复制补充信息到输入框"
                    disabled={Boolean(draft) || Boolean(sendingSupplement)} onClick={() => {
                    setDraft(item.text);
                    setSteeringError(undefined);
                    composer.current?.focus();
                  }}><FileInput size={15} /></button>
                  <button className="steering-action" type="button" title="隐藏提示" aria-label="隐藏这条补充信息的等待提示"
                    onClick={() => {
                      if (session && latest) updateReply({ project_id: session.projectId, session_id: session.id }, latest.id,
                        (reply) => ({ ...reply, pendingSupplements: reply.pendingSupplements?.filter(({ id }) => id !== item.id) }));
                    }}><X size={15} /></button>
                </div>
              </li>)}
            {sendingText && <li className="steering-item">
              <LoaderCircle size={16} className="spin" aria-hidden="true" />
              <div className="steering-item-content" role="status">
                <p>{sendingText}</p>
                <span>发送中</span>
              </div>
            </li>}
          </ul>}
        {approval && <section key={approval.id} className="composer-panel approval-panel" aria-labelledby="approval-title">
          <header className="composer-panel-header">
            <h2 id="approval-title" ref={approvalHeading} tabIndex={-1}><Shield size={17} aria-hidden="true" />工具执行审核</h2>
            {approvals && approvals.length > 1 && <span className="approval-queue" role="status">另有 {approvals.length - 1} 项待审核</span>}
          </header>
          <div className="composer-panel-body">
            {approval.agentName && <p className="approval-agent">由 {approval.agentName} 发起</p>}
            <ul className="approval-list">{approval.calls.map((call) => <li key={call.id}>
              <h3>{call.name}</h3><pre>{formatInput(call.input) ?? '无参数'}</pre>
            </li>)}</ul>
          </div>
          <footer className="composer-panel-footer">
            {approval.error && <p className="composer-panel-error" role="alert">{approval.error}</p>}
            {approval.submitting && <p className="approval-status" role="status">正在提交审核决定…</p>}
            <Button autoInsertSpace={false} disabled={approval.submitting || !busy || stopping} onClick={() => void confirm(false)}>拒绝</Button>
            <Button type="primary" disabled={approval.submitting || !busy || stopping}
              onClick={() => void confirm(true)}>允许执行</Button>
          </footer>
        </section>}
        {askPrompt && session && <AskUserPanel key={askPrompt.id} prompt={askPrompt} disabled={stopping} onAnswer={(answers) => {
          const controller = running.current;
          if (!controller) return Promise.reject(new Error('诊断连接已断开，请重新打开当前会话后提交。'));
          return answerAskUser({ project_id: session.projectId, session_id: session.id }, askPrompt.id, answers, controller.signal);
        }} />}
        <form onSubmit={(event) => { event.preventDefault(); submit(); }}>
          <div className="composer">
            <textarea ref={composer} rows={2} value={draft} aria-label={busy ? '补充信息' : '故障描述'} disabled={Boolean(askPrompt)}
              placeholder={askPrompt ? '请先回答上方的问题…' : approval ? '补充线索，审核后 Agent 会继续读取…' : busy ? '补充线索，或指定优先排查项…' : session ? '继续描述故障，或提出新的问题…' : '描述你遇到的故障…'}
              onChange={(event) => { setDraft(event.target.value); setSteeringError(undefined); }} onKeyDown={(event) => {
                if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
                  event.preventDefault();
                  submit();
                }
              }} />
            <div className="composer-actions">
              <Dropdown menu={projectMenu} trigger={['click']} placement="topLeft" open={composerProjectOpen}
                onOpenChange={setComposerProjectOpen}>
                <button className="project-button composer-project" type="button" aria-haspopup="menu" aria-expanded={composerProjectOpen}
                  aria-label={projectLabel ? `切换项目，当前项目 ${projectLabel}` : '选择项目'} title={projectLabel || '选择项目'}>
                  <Folder size={16} /><span>{projectLabel || '选择项目'}</span><ChevronDown size={14} />
                </button>
              </Dropdown>
              {showStop ? (
                <button className="send" type="button" onClick={() => void stop()} disabled={!canStop}
                  aria-label={stopping ? '正在停止诊断' : '停止本轮诊断'} title="停止本轮诊断">
                  {stopping ? <LoaderCircle size={20} className="spin" aria-hidden="true" />
                    : <Square size={17} fill="currentColor" aria-hidden="true" />}
                </button>
              ) : (
                <button className="send" type="submit" aria-label={busy ? '发送补充信息' : '发送诊断消息'} disabled={!canSubmit}>
                  <ArrowUp size={23} aria-hidden="true" />
                </button>
              )}
            </div>
          </div>
          {steeringError && <p className="steering-error" role="alert">{steeringError}</p>}
          {stopping && <p className="reply-status" role="status">正在停止本轮诊断…</p>}
          {stopError && <p className="steering-error" role="alert">{stopError}</p>}
        </form>
        </div>
      </div>
    </main>

    <Modal title="设置项目 ID" open={settingsOpen} footer={null} onCancel={() => setSettingsOpen(false)} destroyOnHidden>
      <form className="project-form" onSubmit={saveProject}>
        <label htmlFor="project-id">已有项目 ID</label>
        <Input id="project-id" autoFocus value={projectInput} onChange={(event) => setProjectInput(event.target.value)} placeholder="输入后端项目 ID" />
        {session && projectInput.trim() !== session.projectId && <p className="dialog-note">切换项目会开启新的诊断会话。</p>}
        <div className="modal-actions"><Button onClick={() => setSettingsOpen(false)}>取消</Button><Button type="primary" htmlType="submit" disabled={!projectInput.trim()}>保存</Button></div>
      </form>
    </Modal>

  </div>;
}
