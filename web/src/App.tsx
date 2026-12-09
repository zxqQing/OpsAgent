import { Button, Input, Modal } from 'antd';
import {
  Activity, ArrowUp, Bell, Check, ChevronDown, ChevronsLeft, ChevronsRight,
  Circle, FileText, LoaderCircle, Menu, Plus, Settings, ShieldCheck, X,
} from 'lucide-react';
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import opsAgentAvatar from './assets/opsagent-avatar.png';
import {
  applyEvent, confirmTool, failReply, getSession, getSessionList, restoreReply, streamChat, subscribeChat, waitForApproval,
  type ChatSession, type DataContent, type Reply, type ReplyStream, type SessionSummary, type ToolStep,
} from './chat';

type Session = { id: string; projectId: string; title: string; replies: Reply[] };
const selectionKey = 'opsagent.session-selection';

function readSelection(): { projectId: string; sessionId?: string } {
  try {
    const value = JSON.parse(localStorage.getItem(selectionKey) || '{}');
    return {
      projectId: typeof value.projectId === 'string' ? value.projectId : '',
      sessionId: typeof value.sessionId === 'string' ? value.sessionId : undefined,
    };
  } catch {
    return { projectId: '' };
  }
}

const navigation = [
  { title: '项目档案', Icon: FileText },
  { title: '智能诊断', Icon: Activity, active: true },
  { title: '修复验证', Icon: ShieldCheck },
  { title: '监控告警', Icon: Bell },
];

const toolStatus: Record<ToolStep['status'], string> = {
  queued: '等待执行', waiting: '待审核', allowed: '已允许', running: '执行中',
  done: '已完成', denied: '已拒绝', failed: '执行未完成',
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
  review?: () => void;
}) {
  const [expanded, setExpanded] = useState<{ open: boolean; collapseKey?: string }>();
  const manual = expanded?.collapseKey === collapseKey ? expanded?.open : undefined;
  const open = manual ?? (collapseKey === undefined && (live || tools.some((tool) => tool.status === 'failed')));
  return <section className="progress">
    <button className="progress-toggle" type="button" aria-expanded={open} onClick={() => setExpanded({ open: !open, collapseKey })}>
      <ChevronDown size={17} className={open ? '' : 'chevron-closed'} /> 排查进度 <span className="progress-count">{tools.length} 项</span>
    </button>
    {open && <ol className="timeline">
      {tools.map((tool) => {
        const completed = tool.status === 'done';
        const running = tool.status === 'running';
        const blocked = tool.status === 'denied' || tool.status === 'failed';
        return <li key={tool.key} className={`timeline-step ${tool.status}`}>
          <span className="step-marker" aria-hidden="true">
            {completed ? <Check size={13} /> : running ? <LoaderCircle size={16} className="spin" /> : blocked ? <X size={13} /> : <Circle size={17} />}
          </span>
          <div className="step-content">
            <span className="tool-name">{tool.name}</span>
            <span className="step-state">{toolStatus[tool.status]}</span>
            {tool.confirmed === true && tool.status !== 'allowed' && <span className="step-state">审核已允许</span>}
            {tool.status === 'waiting' && review && <button type="button" className="text-button" onClick={review}>查看审核</button>}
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
    {!open && review && <button type="button" className="text-button collapsed-review" onClick={review}>查看审核</button>}
  </section>;
}

function ReplyView({ reply, review }: { reply: Reply; review?: () => void }) {
  const live = reply.status === 'streaming' || reply.status === 'waiting';
  const done = reply.status === 'done';
  const latestText = reply.blocks.filter((block) => block.kind === 'text' && block.text.trim()).at(-1);
  const latestTextIndex = latestText ? reply.blocks.indexOf(latestText) : -1;
  // 流式回复结束前，前端还无法确认哪一段正文是最终输出。
  const answerStart = done && latestTextIndex > 0 ? latestTextIndex : 0;
  const previous = reply.blocks.slice(0, answerStart);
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
      case 'hint':
        return <details key={detailKey} className="tool-details hint-block">
          <summary>提示{block.source && <span className="detail-type">{block.source}</span>}</summary>
          <pre className="output-text" tabIndex={0}>{formatInput(block.content)}</pre>
        </details>;
      case 'progress':
        return <Progress key={block.key} tools={block.tools} live={live}
          collapseKey={done ? 'done' : index < latestTextIndex ? latestText?.key : undefined}
          review={block.tools.some((tool) => tool.status === 'waiting') ? review : undefined} />;
    }
  };

  return <article className="turn">
    <div className="question">{reply.question}</div>
    <div className="assistant">
      <img className="assistant-mark" src={opsAgentAvatar} alt="" />
      <div className="reply-body">
        <div className="assistant-name">OpsAgent</div>
        {previous.some((block) => block.kind !== 'text' || block.text.trim()) && <details className="diagnostic-history">
          <summary>排查过程</summary>
          <div className="diagnostic-history-content">{previous.map(renderBlock)}</div>
        </details>}
        {reply.blocks.slice(answerStart).map((block, index) => renderBlock(block, answerStart + index))}
        {reply.status === 'streaming' && <div className="reply-status" role="status"><LoaderCircle size={15} className="spin" />{reply.blocks.length ? '正在诊断' : '正在连接诊断服务'}</div>}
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
  const [activeId, setActiveId] = useState(initial.sessionId);
  const [projectId, setProjectId] = useState(initial.projectId);
  const [listLoading, setListLoading] = useState(Boolean(initial.projectId));
  const [listError, setListError] = useState(false);
  const [listRetry, setListRetry] = useState(0);
  const [detailLoading, setDetailLoading] = useState(Boolean(initial.projectId && initial.sessionId));
  const [detailError, setDetailError] = useState<string>();
  const [projectInput, setProjectInput] = useState('');
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [draft, setDraft] = useState('');
  const [collapsed, setCollapsed] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [dismissedApproval, setDismissedApproval] = useState<string>();
  const [busy, setBusy] = useState(false);
  const running = useRef<AbortController | null>(null);
  const detailRequest = useRef<AbortController | null>(null);
  const confirmingApproval = useRef<string | undefined>(undefined);
  const viewport = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const stickToEnd = useRef(true);

  const session = sessions.find((item) => item.id === activeId && item.projectId === projectId);
  const selectedSummary = summaries.find((item) => item.session_id === activeId);
  const latest = session?.replies.at(-1);
  const approval = detailLoading || detailError ? undefined : latest?.approval;
  const currentProject = session?.projectId || projectId;

  useEffect(() => {
    if (initial.projectId && initial.sessionId) void loadSession(initial.projectId, initial.sessionId);
    return () => {
      detailRequest.current?.abort();
      running.current?.abort();
      running.current = null;
    };
  }, [initial]);

  useEffect(() => {
    try {
      localStorage.setItem(selectionKey, JSON.stringify({ projectId, sessionId: activeId }));
    } catch {
      // The current page remains usable when browser storage is unavailable.
    }
  }, [projectId, activeId]);

  useEffect(() => {
    if (!projectId) return;
    const controller = new AbortController();
    setListLoading(true);
    setListError(false);
    void getSessionList(projectId, controller.signal).then((items) => {
      if (controller.signal.aborted) return;
      setSummaries((current) => {
        const ids = new Set(items.map((item) => item.session_id));
        return [...current.filter((item) => !ids.has(item.session_id)), ...items]
          .sort((left, right) => Date.parse(right.updated_at) - Date.parse(left.updated_at));
      });
    }).catch(() => {
      if (!controller.signal.aborted) setListError(true);
    }).finally(() => {
      if (!controller.signal.aborted) setListLoading(false);
    });
    return () => controller.abort();
  }, [projectId, listRetry]);
  useLayoutEffect(() => {
    if (stickToEnd.current && viewport.current) viewport.current.scrollTop = viewport.current.scrollHeight;
  }, [session]);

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
        if (reply.finishReason && reply.finishReason !== 'completed') {
          const error = reply.finishReason === 'exceed_max_iters' ? '诊断达到步骤上限，已保留收到的内容。' : '诊断未完成，已保留收到的内容。';
          return failReply(reply, error);
        }
        return { ...reply, status: 'done', approval: undefined };
      });
    } catch (error) {
      if (controller.signal.aborted) return;
      update((reply) => failReply(reply, error instanceof Error ? error.message : '诊断失败。'));
    } finally {
      if (running.current === controller) {
        running.current = null;
        confirmingApproval.current = undefined;
        setBusy(false);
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
      const loaded = {
        id, projectId: project, title: detail.title,
        replies: detail.turns.map((turn) => restoreReply(turn, turn.id === detail.active_turn_id)),
      };
      setSessions((items) => [...items.filter((item) => item.id !== id || item.projectId !== project), loaded]);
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
    setSettingsOpen(true);
  }

  function selectSession(id?: string) {
    setDrawerOpen(false);
    if (id && id === activeId && (detailLoading || running.current)) return;
    detailRequest.current?.abort();
    detailRequest.current = null;
    running.current?.abort();
    running.current = null;
    confirmingApproval.current = undefined;
    setBusy(false);
    setDetailLoading(false);
    setDetailError(undefined);
    stickToEnd.current = true;
    setActiveId(id);
    setDraft('');
    setDismissedApproval(undefined);
    if (id) void loadSession(projectId, id);
  }

  function saveProject(event: FormEvent) {
    event.preventDefault();
    const value = projectInput.trim();
    if (!value) return;
    if (projectId !== value) {
      selectSession();
      setSessions([]);
      setSummaries([]);
      setProjectId(value);
    }
    setSettingsOpen(false);
  }

  function submit() {
    const question = draft.trim();
    if (!question || running.current || approval || detailLoading || (activeId && (!session || detailError))) return;
    if (!currentProject) {
      openSettings();
      return;
    }
    const id = session?.id ?? crypto.randomUUID();
    const reply: Reply = { id: crypto.randomUUID(), question, blocks: [], status: 'streaming' };
    const characters = Array.from(question.replace(/\s+/g, ' '));
    const title = characters.slice(0, 22).join('') + (characters.length > 22 ? '…' : '');
    setSummaries((items) => [
      { session_id: id, title: session?.title || title, updated_at: new Date().toISOString() },
      ...items.filter((item) => item.session_id !== id),
    ]);
    setSessions((items) => session
      ? items.map((item) => item.id === id ? { ...item, replies: [...item.replies, reply] } : item)
      : [{ id, projectId: currentProject, title, replies: [reply] }, ...items]);
    stickToEnd.current = true;
    setActiveId(id);
    setDraft('');
    const target = { project_id: currentProject, session_id: id };
    void observe(target, reply.id, (onEvent, onApproval, signal) =>
      streamChat(target, question, onEvent, onApproval, signal));
  }

  async function confirm(confirmed: boolean) {
    const controller = running.current;
    if (!session || !latest || !approval || !controller || confirmingApproval.current === approval.id) return;
    const target = { project_id: session.projectId, session_id: session.id };
    confirmingApproval.current = approval.id;

    const updateApproval = (submitting: boolean, error?: string) => {
      updateReply(target, latest.id, (reply) => reply.approval?.id === approval.id
        ? { ...reply, approval: { ...reply.approval, submitting }, error }
        : reply);
    };

    updateApproval(true);
    try {
      await confirmTool(target, approval.id, confirmed, controller.signal);
    } catch (error) {
      if (confirmingApproval.current === approval.id) confirmingApproval.current = undefined;
      if (!controller.signal.aborted) {
        updateApproval(false, error instanceof Error ? error.message : '审核提交失败。');
      }
    }
  }

  return <div className={`workspace${collapsed ? ' rail-collapsed' : ''}`}>
    {drawerOpen && <button className="drawer-backdrop" type="button" aria-label="关闭侧栏" onClick={() => setDrawerOpen(false)} />}
    <aside className={`sidebar${drawerOpen ? ' is-open' : ''}`}>
      <div className="brand-row">
        <div className="brand"><img className="brand-mark" src={opsAgentAvatar} alt="" /><span className="rail-label">OpsAgent</span></div>
        <button type="button" className="icon-button rail-toggle" aria-label={collapsed ? '展开侧栏' : '收起侧栏'} onClick={() => setCollapsed(!collapsed)}>
          {collapsed ? <ChevronsRight size={19} /> : <ChevronsLeft size={19} />}
        </button>
        <button type="button" className="icon-button mobile-close" aria-label="关闭侧栏" onClick={() => setDrawerOpen(false)}><X size={20} /></button>
      </div>
      <button type="button" className="new-chat" onClick={() => { selectSession(); composer.current?.focus(); }} title="新建诊断"><Plus size={20} /><span className="rail-label">新建诊断</span></button>
      <nav className="navigation" aria-label="工作台导航">
        {navigation.map(({ title, Icon, active }) => <button key={title} type="button" className={`nav-item${active ? ' selected' : ''}`}
          disabled={!active} aria-current={active ? 'page' : undefined} aria-label={title} title={active ? title : `${title}暂未接入`} onClick={() => setDrawerOpen(false)}>
          <Icon size={22} /><span className="rail-label">{title}</span>
        </button>)}
      </nav>
      <div className="recent rail-label">
        <h2>最近会话</h2>
        {summaries.map((item) => <button key={item.session_id} type="button" className={`session${item.session_id === activeId ? ' active' : ''}`}
          aria-current={item.session_id === activeId ? 'true' : undefined} onClick={() => selectSession(item.session_id)} title={item.title}>{item.title}</button>)}
        {listLoading && <p role="status">正在加载会话…</p>}
        {listError && <p role="alert">会话加载失败。<button className="text-button" onClick={() => setListRetry((attempt) => attempt + 1)}>重试</button></p>}
        {!summaries.length && !listLoading && !listError && <p>暂无会话</p>}
      </div>
      <div className="sidebar-foot"><button type="button" className="nav-item" title="设置" aria-label="设置" onClick={openSettings}><Settings size={22} /><span className="rail-label">设置</span></button></div>
    </aside>

    <main className={`main${activeId ? '' : ' is-empty'}`}>
      <header className="topbar">
        <button type="button" className="icon-button mobile-menu" aria-label="打开侧栏" onClick={() => setDrawerOpen(true)}><Menu size={22} /></button>
        <span className="topbar-title">智能诊断</span>
        <button type="button" className={`project-button${currentProject ? '' : ' needs-project'}`} onClick={openSettings} title={currentProject || '填写已有项目 ID'}>
          {currentProject ? <><FileText size={15} /><span>{currentProject}</span></> : '设置项目 ID'}
          <ChevronDown size={15} />
        </button>
      </header>
      <div className="messages" ref={viewport} onScroll={(event) => {
        const element = event.currentTarget;
        stickToEnd.current = element.scrollHeight - element.scrollTop - element.clientHeight < 90;
      }}>
        <div className="conversation">
          <h1>{session?.title ?? selectedSummary?.title ?? (activeId ? '诊断会话' : '新建诊断')}</h1>
          {detailLoading ? <p className="reply-status" role="status"><LoaderCircle size={15} className="spin" />正在读取会话…</p>
            : detailError && activeId ? <p className="reply-error" role="alert">{detailError} <button className="text-button" onClick={() => void loadSession(projectId, activeId)}>重试</button></p>
            : session ? session.replies.map((reply) => <ReplyView key={reply.id} reply={reply} review={reply.approval ? () => setDismissedApproval(undefined) : undefined} />)
            : <div className="empty-state"><img className="assistant-mark" src={opsAgentAvatar} alt="" /><div>
              <div className="assistant-name">OpsAgent</div>
              <p>{currentProject ? '描述故障现象、涉及的服务和出现时间，开始排查。' : '填写已有项目 ID，然后描述你要排查的故障。'}</p>
            </div></div>}
        </div>
      </div>
      <div className="composer-area">
        <form className="composer" onSubmit={(event) => { event.preventDefault(); submit(); }}>
          <textarea ref={composer} rows={2} value={draft} aria-label="故障描述" placeholder={approval ? '完成工具审核后继续诊断…' : session ? '继续描述故障，或提出新的问题…' : '描述你遇到的故障…'}
            onChange={(event) => setDraft(event.target.value)} onKeyDown={(event) => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
                event.preventDefault();
                submit();
              }
            }} />
          <button className="send" type="submit" aria-label="发送诊断消息" disabled={!draft.trim() || busy || Boolean(approval) || detailLoading || Boolean(activeId && (!session || detailError))}><ArrowUp size={23} /></button>
        </form>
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

    <Modal title="工具执行审核" open={Boolean(approval && approval.id !== dismissedApproval && !settingsOpen)} width={560}
      closable={!approval?.submitting} keyboard={!approval?.submitting} maskClosable={false} onCancel={() => setDismissedApproval(approval?.id)} footer={null}>
      <p className="dialog-note">OpsAgent 请求执行以下工具。请检查参数后决定是否允许。</p>
      <ul className="approval-list">{approval?.calls.map((call) => <li key={call.id}>
        <h3>{call.name}</h3><pre>{formatInput(call.input)}</pre>
      </li>)}</ul>
      {latest?.error && <p className="reply-error" role="alert">{latest.error}</p>}
      <div className="modal-actions"><Button disabled={approval?.submitting} onClick={() => void confirm(false)}>拒绝</Button><Button type="primary" disabled={approval?.submitting} onClick={() => void confirm(true)}>允许执行</Button></div>
      {approval?.submitting && <p className="reply-status" role="status">正在提交审核决定…</p>}
    </Modal>
  </div>;
}
