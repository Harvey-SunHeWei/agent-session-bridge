/* 前后端共享的类型与常量定义（camelCase） */

export const AGENT_TYPES = ['agy', 'claude', 'codex', 'cursor'] as const;
export type AgentType = (typeof AGENT_TYPES)[number];
export const isAgentType = (v: string): v is AgentType =>
  (AGENT_TYPES as readonly string[]).includes(v);
export const AGENT_TYPE_LABELS: Record<AgentType, string> = {
  agy: 'Antigravity',
  claude: 'Claude',
  codex: 'Codex',
  cursor: 'Cursor',
};

export const SESSION_ID_PATTERN =
  /^(?:(agy|claude|codex|cursor):)?[A-Za-z0-9][A-Za-z0-9._-]{3,111}$/;

export function isValidSessionId(raw: string): boolean {
  return SESSION_ID_PATTERN.test(raw) && !raw.includes('..');
}

export function extractAgentTypeFromSessionId(sessionId: string): AgentType {
  const colonIdx = sessionId.indexOf(':');
  if (colonIdx > 0) {
    const prefix = sessionId.slice(0, colonIdx);
    if (isAgentType(prefix)) {
      return prefix;
    }
  }
  return 'agy';
}

export const SESSION_RUN_STATES = ['idle', 'running', 'waiting', 'error'] as const;
export type SessionRunState = (typeof SESSION_RUN_STATES)[number];
export const isSessionRunState = (v: string): v is SessionRunState =>
  (SESSION_RUN_STATES as readonly string[]).includes(v);
export const SESSION_RUN_STATE_LABELS: Record<SessionRunState, string> = {
  idle: '空闲',
  running: '运行中',
  waiting: '等待你',
  error: '异常',
};

export const MESSAGE_ROLES = ['user', 'assistant', 'system'] as const;
export type MessageRole = (typeof MESSAGE_ROLES)[number];
export const isMessageRole = (v: string): v is MessageRole =>
  (MESSAGE_ROLES as readonly string[]).includes(v);

export const MESSAGE_STATUSES = ['streaming', 'done', 'error', 'canceled'] as const;
export type MessageStatus = (typeof MESSAGE_STATUSES)[number];
export const isMessageStatus = (v: string): v is MessageStatus =>
  (MESSAGE_STATUSES as readonly string[]).includes(v);

export const MESSAGE_ORIGINS = ['local', 'mobile'] as const;
export type MessageOrigin = (typeof MESSAGE_ORIGINS)[number];
export const isMessageOrigin = (v: string): v is MessageOrigin =>
  (MESSAGE_ORIGINS as readonly string[]).includes(v);

export const COMMAND_TYPES = [
  'send_prompt',
  'cancel_turn',
  'load_recent',
  'respond_interaction',
] as const;
export type CommandType = (typeof COMMAND_TYPES)[number];
export const isCommandType = (v: string): v is CommandType =>
  (COMMAND_TYPES as readonly string[]).includes(v);

export const COMMAND_STATUSES = [
  'pending',
  'claimed',
  'running',
  'done',
  'failed',
  'canceled',
] as const;
export type CommandStatus = (typeof COMMAND_STATUSES)[number];
export const isCommandStatus = (v: string): v is CommandStatus =>
  (COMMAND_STATUSES as readonly string[]).includes(v);

export const EXEC_MODES = ['accept-edits', 'plan'] as const;
export type ExecMode = (typeof EXEC_MODES)[number];
export const isExecMode = (v: string): v is ExecMode =>
  (EXEC_MODES as readonly string[]).includes(v);
export const EXEC_MODE_LABELS: Record<ExecMode, string> = {
  'accept-edits': '可改代码',
  plan: '只读规划',
};

export const INTERACTION_KINDS = ['permission', 'question'] as const;
export type InteractionKind = (typeof INTERACTION_KINDS)[number];
export const isInteractionKind = (v: string): v is InteractionKind =>
  (INTERACTION_KINDS as readonly string[]).includes(v);

export const MEDIA_KINDS = ['image', 'video_frame'] as const;
export type MediaKind = (typeof MEDIA_KINDS)[number];
export const isMediaKind = (v: string): v is MediaKind =>
  (MEDIA_KINDS as readonly string[]).includes(v);

export const ALLOWED_MEDIA_MIME_TYPES = [
  'image/jpeg',
  'image/png',
  'image/webp',
] as const;
export type AllowedMediaMimeType = (typeof ALLOWED_MEDIA_MIME_TYPES)[number];
export const isAllowedMediaMimeType = (v: string): v is AllowedMediaMimeType =>
  (ALLOWED_MEDIA_MIME_TYPES as readonly string[]).includes(v);

export interface MessageMediaItem {
  kind: MediaKind;
  name: string;
  mimeType: AllowedMediaMimeType;
  dataUrl: string;
  width?: number;
  height?: number;
  timestampSec?: number;
  sourceVideo?: string;
}

export interface ToolCallItem {
  name: string;
  summary?: string;
  status?: string;
  outputPreview?: string;
}

export interface InteractionOption {
  id: string;
  label: string;
  kind?: string;
}

export interface PendingInteraction {
  requestId: string;
  kind: InteractionKind;
  title: string;
  detail?: string;
  options: InteractionOption[];
  multiSelect?: boolean;
  allowFreeText?: boolean;
  questionProgress?: string;
}

export interface StreamingDraft {
  commandId?: string;
  promptText?: string;
  contentMd: string;
  tools: ToolCallItem[];
  status: MessageStatus;
  updatedAt: string;
}

export interface AgentCapabilities {
  canSendPrompt: boolean;
  canCancel: boolean;
  canStreamDraft: boolean;
  canLiveSyncDesktop: boolean;
  canInteractPermission: boolean;
  canInteractMultiSelect: boolean;
  supportedModes: ExecMode[];
}

export interface AgentProviderHealth {
  agentType: AgentType;
  displayName: string;
  installed: boolean;
  ready: boolean;
  transport: string;
  detail: string;
  capabilities: AgentCapabilities;
}

export interface HostMeta {
  version?: string;
  acpReady?: boolean;
  sharedServer?: boolean;
  defaultMode?: string;
  agents?: Record<string, AgentProviderHealth>;
}

export interface BridgeHostView {
  hostId: string;
  hostName: string;
  online: boolean;
  activeTurns: number;
  lastHeartbeatAt: string;
  meta: HostMeta;
}

export interface BridgeSessionView {
  sessionId: string;
  hostId: string;
  agentType: AgentType;
  capabilities?: AgentCapabilities | null;
  title: string;
  workspace: string;
  runState: SessionRunState;
  isPinned: boolean;
  notifyEnabled: boolean;
  stepCount: number;
  lastSyncedStep: number;
  lastPreview: string;
  pendingInteraction: PendingInteraction | null;
  streamingDraft: StreamingDraft | null;
  sourceUpdatedAt: string;
}

export interface BridgeMessageView {
  id: string;
  sessionId: string;
  stepIndex: number;
  role: MessageRole;
  status: MessageStatus;
  origin: MessageOrigin;
  contentMd: string;
  tools: ToolCallItem[];
  media?: MessageMediaItem[];
  truncated: boolean;
  sourceCreatedAt: string;
}

export interface CommandPayload {
  text?: string;
  mode?: ExecMode;
  limit?: number;
  requestId?: string;
  optionId?: string;
  optionIds?: string[];
}

export interface BridgeCommandView {
  id: string;
  hostId: string;
  sessionId: string;
  agentType: AgentType;
  cmdType: CommandType;
  payload: CommandPayload;
  status: CommandStatus;
  errorMsg: string;
  createdAt: string;
  claimedAt: string | null;
  completedAt: string | null;
}

export interface BridgeOverviewResponse {
  host: BridgeHostView | null;
  sessions: BridgeSessionView[];
}

export interface SessionDetailResponse {
  host: BridgeHostView | null;
  session: BridgeSessionView;
  messages: BridgeMessageView[];
  pendingCommands: BridgeCommandView[];
  recentFailedCommands: BridgeCommandView[];
}

export interface SendPromptRequest {
  text: string;
  mode?: ExecMode;
}

export interface UpdatePendingCommandRequest {
  text: string;
  mode?: ExecMode;
}

export interface CommandUpdatedResponse {
  command: BridgeCommandView;
}

export interface RespondInteractionRequest {
  requestId: string;
  optionId?: string;
  optionIds?: string[];
  text?: string;
}

export interface CommandEnqueuedResponse {
  command: BridgeCommandView;
}

export interface UpdateSessionNotifyRequest {
  notifyEnabled: boolean;
}

export interface UpdateSessionNotifyResponse {
  session: BridgeSessionView;
}

/* OpenAPI 桥接协议（本机 daemon -> 妙搭云端） */

export interface BridgeSessionSyncItem {
  sessionId: string;
  agentType?: AgentType;
  capabilities?: AgentCapabilities | null;
  title: string;
  workspace: string;
  runState: SessionRunState;
  isPinned?: boolean;
  stepCount?: number;
  lastSyncedStep?: number;
  lastPreview?: string;
  pendingInteraction?: PendingInteraction | null;
  streamingDraft?: StreamingDraft | null;
  sourceUpdatedAt: string;
}

export type SyncSessionItem = BridgeSessionSyncItem;

export interface BridgeMessageSyncItem {
  sessionId: string;
  stepIndex: number;
  role: MessageRole;
  status: MessageStatus;
  origin: MessageOrigin;
  contentMd: string;
  tools?: ToolCallItem[];
  media?: MessageMediaItem[];
  truncated?: boolean;
  sourceCreatedAt: string;
}

export interface BridgeSyncRequest {
  hostId: string;
  hostName: string;
  activeTurns: number;
  activeCommandIds?: string[];
  meta?: HostMeta;
  sessions?: BridgeSessionSyncItem[];
  replaceSessions?: boolean;
  messages?: BridgeMessageSyncItem[];
}

export interface BridgeSyncResponse {
  ok: boolean;
  serverTime: string;
  syncedSessions: number;
  syncedMessages: number;
  notifyEnabledSessionIds?: string[];
}

export interface BridgeClaimCommandsRequest {
  hostId: string;
  limit?: number;
}

export interface BridgeClaimCommandsResponse {
  commands: BridgeCommandView[];
  serverTime?: string;
  notifyEnabledSessionIds?: string[];
}

export interface BridgeAckCommandRequest {
  hostId: string;
  commandId: string;
  status: 'running' | 'done' | 'failed';
  errorMsg?: string;
}

export interface BridgeAckCommandResponse {
  ok: boolean;
  commandId: string;
  status: CommandStatus;
}
