export type ChatSession = { project_id: string; session_id: string };
type ChatInput =
  | { type: 'message'; text: string }
  | { type: 'approval'; approval_id: string; confirmed: boolean }
  | { type: 'external'; external_id: string; answers: ExternalAnswerGroup[] };

export type ExternalAnswer = { question: string; selected: string[]; other: string | null };
export type ExternalAnswerGroup = { call_id: string; answers: ExternalAnswer[] };
type AskOption = { label: string; description: string; preview: string };
export type AskQuestion = { callId: string; question: string; context: string; multiSelect: boolean; options: AskOption[] };
export type AskPrompt = { id: string; questions: AskQuestion[] };

export type ToolCall = { id: string; name: string; input: unknown };
export type Approval = {
  id: string;
  replyId: string;
  calls: ToolCall[];
  agentName?: string;
  expiresAt?: number;
  submitting?: boolean;
  error?: string;
};
export type ToolStatus = 'queued' | 'waiting' | 'awaiting_answer' | 'allowed' | 'running' | 'done' | 'denied' | 'failed' | 'interrupted';

type TextBlock = { kind: 'text' | 'thinking'; key: string; text: string; complete: boolean };
export type DataContent = { key: string; mediaType: string; name: string; base64: string; url: string };
type DataBlock = { kind: 'data'; key: string; content: DataContent };
type HintBlock = { kind: 'hint'; key: string; source: string; content: unknown };
type SteeringBlock = { kind: 'steering'; key: string; id: string; text: string };
type PendingSupplement = { id: string; text: string };
export type ToolStep = {
  key: string;
  name: string;
  status: ToolStatus;
  backgroundTaskId?: string;
  input?: unknown;
  confirmed?: boolean;
  output?: string;
  dataOutputs?: DataContent[];
};
type ProgressBlock = { kind: 'progress'; key: string; tools: ToolStep[] };
type ReplyBlock = TextBlock | ProgressBlock | DataBlock | HintBlock | SteeringBlock;
type StreamEvent = { id: string; name: string; data: Record<string, unknown> };
export type SessionSummary = ChatSession & { title: string; updated_at: string };
type SavedTurn = { id: string; question: string; events: StreamEvent[] };
export type SessionDetail = SessionSummary & {
  turns: SavedTurn[];
  active_turn_id: string | null;
  after: number;
};
export type ReplyStream = (
  onEvent: (event: StreamEvent) => void,
  onApproval: (approval: Approval) => void,
  signal: AbortSignal,
) => Promise<void>;
export type Reply = {
  id: string;
  turnId?: string;
  question: string;
  blocks: ReplyBlock[];
  status: 'streaming' | 'waiting' | 'done' | 'error' | 'interrupted';
  approvals?: Approval[];
  askPrompt?: AskPrompt;
  error?: string;
  finishReason?: string;
  steeringReplyId?: string;
  pendingSupplements?: PendingSupplement[];
  turnEnded?: boolean;
};

const object = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const string = (value: unknown) => typeof value === 'string' ? value : '';

export class ChatError extends Error {
  constructor(message: string, readonly status?: number) {
    super(message);
  }
}

async function getHistory<T>(path: string, signal: AbortSignal, projectId?: string): Promise<T> {
  const query = projectId === undefined ? '' : `?${new URLSearchParams({ project_id: projectId })}`;
  const response = await fetch(`/api/sessions${path}${query}`, { signal });
  if (!response.ok) {
    const error: unknown = await response.json().catch(() => null);
    throw new ChatError((object(error) && string(error.detail)) || '读取会话失败。', response.status);
  }
  return response.json();
}

export function getSessionList(projectId: string, signal: AbortSignal) {
  return getHistory<SessionSummary[]>('', signal, projectId);
}

export function getRecentSessions(signal: AbortSignal) {
  return getHistory<SessionSummary[]>('', signal);
}

export function getSession(session: ChatSession, signal: AbortSignal) {
  return getHistory<SessionDetail>(`/${encodeURIComponent(session.session_id)}`, signal, session.project_id);
}

function parseApproval(data: StreamEvent['data']): Approval | undefined {
  const { approval_id, reply_id, tool_calls } = data;
  const calls = Array.isArray(tool_calls) ? tool_calls.flatMap((call: unknown) => {
    if (!object(call) || !string(call.id) || !string(call.name)) return [];
    return [{ id: string(call.id), name: string(call.name), input: call.input }];
  }) : [];
  if (!string(approval_id) || !string(reply_id) || !calls.length) return undefined;
  const expiresAt = Date.parse(string(data.expires_at));
  return {
    id: string(approval_id), replyId: string(reply_id), calls,
    agentName: string(data.agent_name) || undefined,
    expiresAt: Number.isFinite(expiresAt) ? expiresAt : undefined,
  };
}

function parseAskPrompt(data: StreamEvent['data']): AskPrompt | undefined {
  const id = string(data.external_id);
  if (!id || !Array.isArray(data.tool_calls) || !data.tool_calls.length) return undefined;
  const questions: AskQuestion[] = [];
  for (const call of data.tool_calls) {
    if (!object(call) || call.name !== 'AskUser' || !string(call.id)) return undefined;
    let input = call.input;
    if (typeof input === 'string') {
      try { input = JSON.parse(input); } catch { return undefined; }
    }
    if (!object(input) || !Array.isArray(input.questions) || !input.questions.length) return undefined;
    for (const value of input.questions) {
      if (!object(value) || !string(value.question) || !Array.isArray(value.options)) return undefined;
      const options = value.options.flatMap((option: unknown) => object(option) && string(option.label)
        ? [{ label: string(option.label), description: string(option.description), preview: string(option.preview) }]
        : []);
      if (options.length < 2 || options.length !== value.options.length) return undefined;
      questions.push({
        callId: string(call.id), question: string(value.question),
        context: string(value.context), multiSelect: value.multi_select === true, options,
      });
    }
  }
  return { id, questions };
}

export async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<StreamEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let id = '';
  let name = '';
  let data: string[] = [];
  try {
    for (;;) {
      const chunk = await reader.read();
      buffer += decoder.decode(chunk.value, { stream: !chunk.done });
      let newline = buffer.indexOf('\n');
      while (newline >= 0) {
        const line = buffer.slice(0, newline).replace(/\r$/, '');
        buffer = buffer.slice(newline + 1);
        if (!line) {
          if (data.length) {
            const payload: unknown = JSON.parse(data.join('\n'));
            if (object(payload)) yield { id, name: name || string(payload.type), data: payload };
          }
          id = '';
          name = '';
          data = [];
        } else if (line.startsWith('id:')) {
          id = line.slice(3).trim();
        } else if (line.startsWith('event:')) {
          name = line.slice(6).trim();
        } else if (line.startsWith('data:')) {
          data.push(line.slice(5).replace(/^ /, ''));
        }
        newline = buffer.indexOf('\n');
      }
      if (chunk.done) break;
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

async function submitInput(session: ChatSession, input: ChatInput, signal: AbortSignal) {
  const operation = { message: '诊断请求', approval: '审核提交', external: '答复提交' }[input.type];
  let response: Response;
  try {
    response = await fetch('/api/chat/', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...session, input }),
      signal,
    });
  } catch {
    throw new ChatError(`无法完成${operation}，请检查连接后重试。`);
  }
  if (response.status !== 202) {
    const error: unknown = await response.json().catch(() => null);
    const detail = object(error) ? string(error.detail) : '';
    throw new ChatError(detail || `${operation}失败（HTTP ${response.status}）。`, response.status);
  }
  const { after, turn_id } = await response.json();
  return { after: String(after), turnId: string(turn_id) };
}

export async function streamChat(
  session: ChatSession,
  text: string,
  onEvent: (event: StreamEvent) => void,
  onApproval: (approval: Approval) => void,
  signal: AbortSignal,
  onAccepted: (turnId: string) => void,
): Promise<void> {
  const { after, turnId } = await submitInput(session, { type: 'message', text }, signal);
  if (turnId && !signal.aborted) onAccepted(turnId);
  await subscribeChat(session, after, onEvent, onApproval, signal);
}

export async function subscribeChat(
  session: ChatSession,
  cursor: number | string,
  onEvent: (event: StreamEvent) => void,
  onApproval: (approval: Approval) => void,
  signal: AbortSignal,
): Promise<void> {
  let after = String(cursor);
  for (let attempt = 0; attempt < 2; attempt++) {
    const query = new URLSearchParams({ project_id: session.project_id, after });
    try {
      const response = await fetch(`/api/chat/sessions/${encodeURIComponent(session.session_id)}/stream?${query}`, {
        headers: { Accept: 'text/event-stream' },
        signal,
      });
      if (!response.ok || !response.body || !response.headers.get('content-type')?.includes('text/event-stream')) {
        throw new ChatError('服务未返回诊断事件流，请检查 FastAPI 和代理配置。', response.status);
      }
      for await (const event of readEvents(response.body)) {
        if (event.id) after = event.id;
        onEvent(event);
        if (event.name === 'done') return;
        if (event.name === 'chat_error') throw new ChatError(string(event.data.message) || '诊断失败。');
        if (event.name === 'REQUIRE_USER_CONFIRM') {
          const approval = parseApproval(event.data);
          if (!approval) throw new ChatError('服务返回了不完整的工具审核信息。');
          onApproval(approval);
        }
      }
    } catch (error) {
      if (error instanceof ChatError || signal.aborted) throw error;
    }
  }
  throw new ChatError('诊断连接提前结束，已保留收到的内容。');
}

export async function confirmTool(session: ChatSession, approvalId: string, confirmed: boolean, signal: AbortSignal): Promise<void> {
  await submitInput(session, { type: 'approval', approval_id: approvalId, confirmed }, signal);
}

export async function answerAskUser(session: ChatSession, externalId: string, answers: ExternalAnswerGroup[], signal: AbortSignal): Promise<void> {
  await submitInput(session, { type: 'external', external_id: externalId, answers }, signal);
}

export async function stopChat(session: ChatSession, turnId: string, signal: AbortSignal): Promise<void> {
  let response: Response;
  try {
    response = await fetch(`/api/chat/sessions/${encodeURIComponent(session.session_id)}/stop`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ project_id: session.project_id, turn_id: turnId }),
      signal,
    });
  } catch {
    throw new ChatError('无法提交停止请求，请检查连接后重试。');
  }
  if (response.status !== 202) {
    const error: unknown = await response.json().catch(() => null);
    throw new ChatError((object(error) && string(error.detail)) || '停止请求失败，请重试。', response.status);
  }
}

export async function steerChat(session: ChatSession, replyId: string, text: string, signal: AbortSignal): Promise<string> {
  let response: Response;
  try {
    response = await fetch('/api/chat/steer', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...session, reply_id: replyId, text }),
      signal,
    });
  } catch {
    throw new ChatError('连接中断，无法确认补充信息是否已提交。');
  }
  const payload: unknown = await response.json().catch(() => null);
  if (response.status === 202 && object(payload) && string(payload.steering_id)) return string(payload.steering_id);
  if (response.status === 409) {
    throw new ChatError((object(payload) && string(payload.detail)) || 'Agent 当前无法接收补充信息。', 409);
  }
  throw new ChatError((object(payload) && string(payload.detail)) || '提交补充信息失败，草稿已保留。', response.status);
}

function updateTool(
  reply: Reply, key: string, change: Partial<ToolStep> | ((tool: ToolStep) => Partial<ToolStep>),
): Reply {
  const update = (tool: ToolStep) => ({
    ...tool, ...(typeof change === 'function' ? change(tool) : change),
  });
  const group = reply.blocks.find((block): block is ProgressBlock =>
    block.kind === 'progress' && block.tools.some((tool) => tool.key === key));
  if (group) {
    return {
      ...reply,
      blocks: reply.blocks.map((block) => block === group
        ? { ...group, tools: group.tools.map((tool) => tool.key === key ? update(tool) : tool) }
        : block),
    };
  }
  const tool = update({ key, name: '工具调用', status: 'queued' });
  const last = reply.blocks.at(-1);
  const blocks = last?.kind === 'progress'
    ? [...reply.blocks.slice(0, -1), { ...last, tools: [...last.tools, tool] }]
    : [...reply.blocks, { kind: 'progress' as const, key, tools: [tool] }];
  return { ...reply, blocks };
}

export function waitForApproval(reply: Reply, approval: Approval): Reply {
  if (reply.turnEnded || reply.approvals?.some(({ id }) => id === approval.id)) return reply;
  const updated = approval.calls.reduce((current, call) => updateTool(current, `${approval.replyId}:${call.id}`, {
    name: call.name, input: call.input, status: 'waiting',
  }), reply);
  return { ...updated, status: 'waiting', approvals: [...(reply.approvals ?? []), approval], error: undefined };
}

function removeApproval(reply: Reply, approvalId: string): Reply {
  if (!reply.approvals?.some(({ id }) => id === approvalId)) return reply;
  const approvals = reply.approvals.filter(({ id }) => id !== approvalId);
  return { ...reply, approvals, status: approvals.length || reply.askPrompt ? 'waiting' : 'streaming' };
}

function markApprovalFailed(reply: Reply, approval: Approval): Reply {
  return approval.calls.reduce((current, call) => updateTool(current, `${approval.replyId}:${call.id}`, {
    status: 'failed',
  }), reply);
}

export function dismissApproval(reply: Reply, approvalId: string): Reply {
  const approval = reply.approvals?.find(({ id }) => id === approvalId);
  return approval ? removeApproval(markApprovalFailed(reply, approval), approvalId) : reply;
}

export function expireApprovals(reply: Reply, now: number): Reply {
  return (reply.approvals ?? []).reduce((current, approval) =>
    approval.expiresAt !== undefined && approval.expiresAt <= now ? dismissApproval(current, approval.id) : current,
  reply);
}

export function failReply(reply: Reply, error: string): Reply {
  const updated = (reply.approvals ?? []).reduce(markApprovalFailed, reply);
  const blocks = updated.turnEnded ? updated.blocks.map((block) => block.kind === 'progress' ? {
    ...block, tools: block.tools.map((tool) => tool.status === 'awaiting_answer' ? { ...tool, status: 'failed' as const } : tool),
  } : block) : updated.blocks;
  return { ...updated, blocks, status: 'error', approvals: undefined, error };
}

export function restoreReply(turn: SavedTurn, active: boolean, cached?: Reply): Reply {
  let reply: Reply = { id: turn.id, turnId: turn.id, question: turn.question, blocks: [], status: 'streaming' };
  for (const event of turn.events) {
    reply = applyEvent(reply, event);
    if (event.name === 'REQUIRE_USER_CONFIRM') {
      const approval = parseApproval(event.data);
      if (approval) reply = waitForApproval(reply, approval);
    } else if (event.name === 'chat_error') {
      reply = failReply(reply, string(event.data.message) || '诊断失败。');
    }
  }
  if (!active) {
    return {
      ...reply, status: reply.status === 'error' || reply.status === 'interrupted' ? reply.status : 'done',
      approvals: undefined, askPrompt: undefined,
      turnEnded: true, steeringReplyId: undefined, pendingSupplements: undefined,
    };
  }
  const knownReplyId = cached?.steeringReplyId;
  const sameTurn = cached?.turnId === turn.id || Boolean(knownReplyId && (
    reply.steeringReplyId === knownReplyId || turn.events.some((event) => event.data.reply_id === knownReplyId)
  ));
  if (sameTurn && !reply.turnEnded) {
    reply.pendingSupplements = cached?.pendingSupplements?.filter(({ id }) =>
      !reply.blocks.some((block) => block.kind === 'steering' && block.id === id));
  }
  return reply;
}

function putBlock(reply: Reply, block: ReplyBlock): Reply {
  const blocks = reply.blocks.some((current) => current.key === block.key)
    ? reply.blocks.map((current) => current.key === block.key ? block : current)
    : [...reply.blocks, block];
  return { ...reply, blocks };
}

function appendData(key: string, data: StreamEvent['data'], previous?: DataContent): DataContent {
  return {
    key,
    mediaType: string(data.media_type) || previous?.mediaType || '',
    name: string(data.name) || previous?.name || '',
    base64: (previous?.base64 ?? '') + string(data.data),
    url: string(data.url) || previous?.url || '',
  };
}

function isRuntimeStateSource(source: unknown): boolean {
  if (typeof source === 'string') {
    try {
      source = JSON.parse(source);
    } catch {
      return false;
    }
  }
  return object(source) && source.label === 'System' && source.sublabel === 'Runtime State';
}

export function applyEvent(reply: Reply, event: StreamEvent): Reply {
  const { name, data } = event;
  const replyId = string(data.reply_id);
  const blockId = string(data.block_id);
  if (name === 'done' && data.reason === 'interrupted') {
    const blocks = reply.blocks.map((block) => block.kind === 'progress' ? {
      ...block,
      tools: block.tools.map((tool) => ['done', 'denied', 'failed'].includes(tool.status)
        ? tool : { ...tool, status: 'interrupted' as const }),
    } : block);
    return {
      ...reply, blocks, status: 'interrupted', turnEnded: true, error: undefined,
      approvals: undefined, askPrompt: undefined, steeringReplyId: undefined, pendingSupplements: undefined,
    };
  }
  // A chat_error without a cursor can indicate an expired replay rather than a finished turn.
  if (name === 'done' || (name === 'chat_error' && event.id)) {
    return { ...reply, turnEnded: true, steeringReplyId: undefined, pendingSupplements: undefined, askPrompt: undefined };
  }
  if (name === 'REQUIRE_EXTERNAL_EXECUTION') {
    const askPrompt = parseAskPrompt(data);
    if (!askPrompt) return { ...reply, status: 'waiting', error: '服务返回了无法显示的提问。' };
    const callIds = new Set(askPrompt.questions.map((question) => question.callId));
    const updated = [...callIds].reduce((current, id) => updateTool(current, `${replyId}:${id}`, {
      name: '询问用户', status: 'awaiting_answer',
    }), reply);
    return { ...updated, status: 'waiting', askPrompt, error: undefined };
  }
  if (name === 'EXTERNAL_EXECUTION_RESULT' && reply.askPrompt && reply.askPrompt.id === data.external_id) {
    const callIds = new Set(reply.askPrompt.questions.map((question) => question.callId));
    const updated = [...callIds].reduce((current, id) => updateTool(current, `${replyId}:${id}`, { status: 'done' }), reply);
    return { ...updated, status: reply.approvals?.length ? 'waiting' : 'streaming', askPrompt: undefined, error: undefined };
  }
  if (name === 'REPLY_START' && replyId) {
    return { ...reply, steeringReplyId: replyId };
  }
  if (name === 'CUSTOM' && data.name === 'steering_open' && object(data.value) && string(data.value.reply_id)) {
    return { ...reply, steeringReplyId: string(data.value.reply_id) };
  }
  const blockEvent = /^(TEXT|THINKING|DATA)_BLOCK_(START|DELTA|END)$/.exec(name);
  if (blockId && blockEvent) {
    const [, family, phase] = blockEvent;
    const key = `${replyId}:${family}:${blockId}`;
    const previous = reply.blocks.find((block) => block.key === key);
    if (family === 'DATA') {
      const content = appendData(key, data, previous?.kind === 'data' ? previous.content : undefined);
      return putBlock(reply, { kind: 'data', key, content });
    }
    const kind = family === 'TEXT' ? 'text' : 'thinking';
    const existingText = previous?.kind === kind ? previous.text : '';
    const text = phase === 'END' && typeof data.text === 'string'
      ? data.text
      : existingText + string(data.delta);
    return putBlock(reply, { kind, key, text, complete: phase === 'END' });
  }
  if (blockId && name === 'HINT_BLOCK') {
    if (isRuntimeStateSource(data.source)) return reply;
    if (data.source === 'steering' && blockId.endsWith(':0') && Array.isArray(data.hint)) {
      const text = data.hint.map((part: unknown) => object(part) && part.type === 'text' ? string(part.text) : '').join('');
      if (text) {
        const id = blockId.slice(0, -2);
        const pendingSupplements = reply.pendingSupplements?.filter((item) => item.id !== id);
        return putBlock({ ...reply, pendingSupplements }, { kind: 'steering', key: `${replyId}:hint:${blockId}`, id, text });
      }
    }
    return putBlock(reply, {
      kind: 'hint', key: `${replyId}:hint:${blockId}`, source: string(data.source), content: data.hint,
    });
  }
  if (name === 'REPLY_END') return { ...reply, finishReason: string(data.finished_reason) };
  if (name === 'USER_CONFIRM_RESULT' && Array.isArray(data.confirm_results)) {
    const updated = data.confirm_results.reduce((current: Reply, result: unknown) => {
      if (!object(result) || !string(result.tool_call_id) || typeof result.confirmed !== 'boolean') return current;
      return updateTool(current, `${replyId}:${result.tool_call_id}`, {
        confirmed: result.confirmed, status: result.confirmed ? 'allowed' : 'denied',
      });
    }, reply);
    return removeApproval(updated, string(data.approval_id));
  }
  const toolId = string(data.tool_call_id);
  if (!toolId) return reply;
  const key = `${replyId}:${toolId}`;
  const toolName = string(data.tool_call_name);
  if (name === 'TOOL_CALL_START') return updateTool(reply, key, {
    name: toolName || '工具调用', status: 'queued', ...(data.input === undefined ? {} : { input: data.input }),
  });
  if (name === 'TOOL_RESULT_START') {
    return updateTool(reply, key, (tool) => ({
      name: toolName || tool.name, status: tool.status === 'denied' ? 'denied' : 'running',
    }));
  }
  if (name === 'TOOL_RESULT_TEXT_DELTA') {
    return updateTool(reply, key, (tool) => ({ output: (tool.output ?? '') + string(data.delta) }));
  }
  if (name === 'TOOL_RESULT_DATA_DELTA') {
    return updateTool(reply, key, (tool) => {
      const dataKey = blockId || event.id || String(tool.dataOutputs?.length ?? 0);
      const outputs = tool.dataOutputs ?? [];
      const previous = outputs.find((output) => output.key === dataKey);
      const updated = appendData(dataKey, data, previous);
      return { dataOutputs: previous
        ? outputs.map((output) => output === previous ? updated : output)
        : [...outputs, updated] };
    });
  }
  if (name === 'TOOL_RESULT_END') {
    const metadata = object(data.metadata) ? data.metadata : undefined;
    const backgroundTaskId = string(metadata?.background_task_id);
    if (metadata?.tool_state === 'running' && backgroundTaskId) {
      return updateTool(reply, key, { status: 'running', backgroundTaskId, output: undefined });
    }
    const state = string(data.state).toLowerCase();
    return updateTool(reply, key, {
      backgroundTaskId: undefined,
      status: state === 'success' || state === 'completed' ? 'done'
        : state === 'denied' || state === 'interrupted' ? state : 'failed',
    });
  }
  return reply;
}
