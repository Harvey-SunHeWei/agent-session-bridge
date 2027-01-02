import {
  BadRequestException,
  ConflictException,
  ForbiddenException,
  Inject,
  Injectable,
  Logger,
  NotFoundException,
} from '@nestjs/common';
import {
  DRIZZLE_DATABASE,
  type PostgresJsDatabase,
} from '@lark-apaas/fullstack-nestjs-core';
import { and, asc, desc, eq, gte, inArray, lte, ne, notInArray, or, sql } from 'drizzle-orm';
import {
  bridgeCommands,
  bridgeHosts,
  bridgeMessages,
  bridgeSessions,
} from '@server/database/schema';
import {
  AGENT_TYPE_LABELS,
  extractAgentTypeFromSessionId,
  isAgentType,
  isAllowedMediaMimeType,
  isCommandStatus,
  isCommandType,
  isExecMode,
  isInteractionKind,
  isMediaKind,
  isMessageOrigin,
  isMessageRole,
  isMessageStatus,
  isSessionRunState,
  isValidSessionId,
  type AgentCapabilities,
  type AgentProviderHealth,
  type AgentType,
  type BridgeAckCommandRequest,
  type BridgeAckCommandResponse,
  type BridgeClaimCommandsRequest,
  type BridgeClaimCommandsResponse,
  type BridgeCommandView,
  type BridgeHostView,
  type BridgeMessageSyncItem,
  type BridgeMessageView,
  type BridgeOverviewResponse,
  type BridgeSessionSyncItem,
  type BridgeSessionView,
  type BridgeSyncRequest,
  type BridgeSyncResponse,
  type CommandEnqueuedResponse,
  type CommandPayload,
  type CommandStatus,
  type CommandType,
  type CommandUpdatedResponse,
  type ExecMode,
  type HostMeta,
  type InteractionOption,
  type MessageMediaItem,
  type PendingInteraction,
  type RespondInteractionRequest,
  type SendPromptRequest,
  type SessionDetailResponse,
  type StreamingDraft,
  type ToolCallItem,
  type UpdatePendingCommandRequest,
  type UpdateSessionNotifyResponse,
} from '@shared/api.interface';

const HOST_ONLINE_THRESHOLD_MS = 75_000;
const ACTIVE_COMMAND_STATUSES: CommandStatus[] = ['pending', 'claimed', 'running'];
const CLAIMED_OR_RUNNING_STATUSES: CommandStatus[] = ['claimed', 'running'];
const DEFAULT_RECENT_MESSAGES_LIMIT = 35;
const MAX_DISPLAY_SESSIONS = 50;
const MAX_ACTIVE_PROMPTS_PER_SESSION = 5;
const PENDING_COMMAND_TTL_MS = 90_000;
const SHORT_COMMAND_TTL_MS = 60_000;
const PROMPT_CLAIMED_TTL_MS = 300_000;
const PROMPT_RUNNING_TTL_MS = 2_100_000;
const QUEUED_BEHIND_ACTIVE_TTL_MS = PROMPT_RUNNING_TTL_MS;
const ORPHAN_RUNNING_RECONCILE_GRACE_MS = 20_000;
const RECENT_FAILED_WINDOW_MS = 90_000;
const MAX_MEDIA_ITEMS_PER_MESSAGE = 6;
const MAX_MEDIA_DATA_URL_CHARS = 260_000;
const MAX_MEDIA_TOTAL_CHARS_PER_MESSAGE = 460_000;
const MAX_RESPONSE_MEDIA_MESSAGES = 6;
const MAX_RESPONSE_MEDIA_TOTAL_CHARS = 750_000;
const SAFE_IMAGE_DATA_URL_RE =
  /^data:image\/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+=*$/;

function matchesImageMagicBytes(
  mimeType: 'image/jpeg' | 'image/png' | 'image/webp',
  base64Payload: string,
): boolean {
  try {
    const head = Buffer.from(base64Payload.slice(0, 24), 'base64');
    if (mimeType === 'image/jpeg') {
      return head.length >= 3 && head[0] === 0xff && head[1] === 0xd8 && head[2] === 0xff;
    }
    if (mimeType === 'image/png') {
      return (
        head.length >= 8 &&
        head[0] === 0x89 &&
        head[1] === 0x50 &&
        head[2] === 0x4e &&
        head[3] === 0x47 &&
        head[4] === 0x0d &&
        head[5] === 0x0a &&
        head[6] === 0x1a &&
        head[7] === 0x0a
      );
    }
    if (mimeType === 'image/webp') {
      return (
        head.length >= 12 &&
        head.subarray(0, 4).toString('ascii') === 'RIFF' &&
        head.subarray(8, 12).toString('ascii') === 'WEBP'
      );
    }
    return false;
  } catch {
    return false;
  }
}

type HostRow = typeof bridgeHosts.$inferSelect;
type SessionRow = typeof bridgeSessions.$inferSelect;
type MessageRow = typeof bridgeMessages.$inferSelect;
type CommandRow = typeof bridgeCommands.$inferSelect;

function isPgUniqueViolation(error: unknown): boolean {
  if (typeof error !== 'object' || error === null) {
    return false;
  }
  const directCode = (error as { code?: unknown }).code;
  if (directCode === '23505') {
    return true;
  }
  const cause = (error as { cause?: { code?: unknown } }).cause;
  return cause?.code === '23505';
}

function sanitizeMedia(raw: unknown): MessageMediaItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: MessageMediaItem[] = [];
  let totalChars = 0;
  for (const item of raw) {
    if (out.length >= MAX_MEDIA_ITEMS_PER_MESSAGE) {
      break;
    }
    if (typeof item !== 'object' || item === null || Array.isArray(item)) {
      continue;
    }
    const obj = item as Record<string, unknown>;
    if (
      typeof obj.kind !== 'string' ||
      !isMediaKind(obj.kind) ||
      typeof obj.name !== 'string' ||
      !obj.name.trim() ||
      typeof obj.mimeType !== 'string' ||
      !isAllowedMediaMimeType(obj.mimeType) ||
      typeof obj.dataUrl !== 'string'
    ) {
      continue;
    }
    const dataUrl = obj.dataUrl.trim();
    const expectedPrefix = `data:${obj.mimeType};base64,`;
    if (
      dataUrl.length > MAX_MEDIA_DATA_URL_CHARS ||
      totalChars + dataUrl.length > MAX_MEDIA_TOTAL_CHARS_PER_MESSAGE ||
      !SAFE_IMAGE_DATA_URL_RE.test(dataUrl) ||
      !dataUrl.startsWith(expectedPrefix) ||
      !matchesImageMagicBytes(obj.mimeType, dataUrl.slice(expectedPrefix.length))
    ) {
      continue;
    }
    totalChars += dataUrl.length;
    const clean: MessageMediaItem = {
      kind: obj.kind,
      name: obj.name.trim().slice(0, 160),
      mimeType: obj.mimeType,
      dataUrl,
    };
    if (typeof obj.width === 'number' && Number.isFinite(obj.width) && obj.width > 0) {
      clean.width = Math.min(4096, Math.round(obj.width));
    }
    if (typeof obj.height === 'number' && Number.isFinite(obj.height) && obj.height > 0) {
      clean.height = Math.min(4096, Math.round(obj.height));
    }
    if (
      typeof obj.timestampSec === 'number' &&
      Number.isFinite(obj.timestampSec) &&
      obj.timestampSec >= 0
    ) {
      clean.timestampSec = Math.round(obj.timestampSec * 10) / 10;
    }
    if (typeof obj.sourceVideo === 'string' && obj.sourceVideo.trim()) {
      clean.sourceVideo = obj.sourceVideo.trim().slice(0, 160);
    }
    out.push(clean);
  }
  return out;
}

function sanitizeTools(raw: unknown): ToolCallItem[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: ToolCallItem[] = [];
  for (const item of raw) {
    if (typeof item !== 'object' || item === null) {
      continue;
    }
    const obj = item as Record<string, unknown>;
    if (typeof obj.name !== 'string' || !obj.name) {
      continue;
    }
    out.push({
      name: obj.name,
      summary: typeof obj.summary === 'string' ? obj.summary : undefined,
      status: typeof obj.status === 'string' ? obj.status : undefined,
      outputPreview: typeof obj.outputPreview === 'string' ? obj.outputPreview : undefined,
    });
  }
  return out;
}

function sanitizePendingInteraction(raw: unknown): PendingInteraction | null {
  if (typeof raw !== 'object' || raw === null) {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (
    typeof obj.requestId !== 'string' ||
    !obj.requestId ||
    typeof obj.title !== 'string' ||
    typeof obj.kind !== 'string' ||
    !isInteractionKind(obj.kind) ||
    !Array.isArray(obj.options)
  ) {
    return null;
  }
  const options: InteractionOption[] = [];
  for (const opt of obj.options) {
    if (typeof opt !== 'object' || opt === null) {
      continue;
    }
    const rec = opt as Record<string, unknown>;
    if (typeof rec.id === 'string' && rec.id && typeof rec.label === 'string') {
      options.push({
        id: rec.id,
        label: rec.label,
        kind: typeof rec.kind === 'string' ? rec.kind : undefined,
      });
    }
  }
  return {
    requestId: obj.requestId,
    kind: obj.kind,
    title: obj.title,
    detail: typeof obj.detail === 'string' ? obj.detail : undefined,
    options,
    multiSelect: typeof obj.multiSelect === 'boolean' ? obj.multiSelect : undefined,
    allowFreeText:
      typeof obj.allowFreeText === 'boolean' ? obj.allowFreeText : undefined,
    questionProgress:
      typeof obj.questionProgress === 'string' ? obj.questionProgress : undefined,
  };
}

function sanitizeCapabilities(raw: unknown): AgentCapabilities | null {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const hasKnownField =
    typeof obj.canSendPrompt === 'boolean' ||
    typeof obj.canCancel === 'boolean' ||
    typeof obj.canStreamDraft === 'boolean' ||
    typeof obj.canLiveSyncDesktop === 'boolean' ||
    typeof obj.canInteractPermission === 'boolean' ||
    typeof obj.canInteractMultiSelect === 'boolean' ||
    Array.isArray(obj.supportedModes);
  if (!hasKnownField) {
    return null;
  }
  const canSendPrompt =
    typeof obj.canSendPrompt === 'boolean' ? obj.canSendPrompt : true;
  const parsedModes: ExecMode[] = [];
  if (Array.isArray(obj.supportedModes)) {
    for (const mode of obj.supportedModes) {
      if (typeof mode === 'string' && isExecMode(mode) && !parsedModes.includes(mode)) {
        parsedModes.push(mode);
      }
    }
  }
  const supportedModes: ExecMode[] = Array.isArray(obj.supportedModes)
    ? parsedModes
    : canSendPrompt
      ? ['accept-edits', 'plan']
      : [];
  return {
    canSendPrompt,
    canCancel: typeof obj.canCancel === 'boolean' ? obj.canCancel : true,
    canStreamDraft:
      typeof obj.canStreamDraft === 'boolean' ? obj.canStreamDraft : false,
    canLiveSyncDesktop:
      typeof obj.canLiveSyncDesktop === 'boolean' ? obj.canLiveSyncDesktop : false,
    canInteractPermission:
      typeof obj.canInteractPermission === 'boolean'
        ? obj.canInteractPermission
        : false,
    canInteractMultiSelect:
      typeof obj.canInteractMultiSelect === 'boolean'
        ? obj.canInteractMultiSelect
        : false,
    supportedModes,
  };
}

function sanitizeAgentProviderHealth(
  key: string,
  raw: unknown,
): AgentProviderHealth | null {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const rawType = typeof obj.agentType === 'string' ? obj.agentType : key;
  if (!isAgentType(rawType)) {
    return null;
  }
  const capabilities: AgentCapabilities = sanitizeCapabilities(obj.capabilities) ?? {
    canSendPrompt: true,
    canCancel: true,
    canStreamDraft: false,
    canLiveSyncDesktop: false,
    canInteractPermission: false,
    canInteractMultiSelect: false,
    supportedModes: ['accept-edits', 'plan'],
  };
  return {
    agentType: rawType,
    displayName:
      typeof obj.displayName === 'string' && obj.displayName.trim().length > 0
        ? obj.displayName.trim().slice(0, 64)
        : AGENT_TYPE_LABELS[rawType],
    installed: Boolean(obj.installed),
    ready: Boolean(obj.ready),
    transport: typeof obj.transport === 'string' ? obj.transport.slice(0, 64) : '',
    detail: typeof obj.detail === 'string' ? obj.detail.slice(0, 300) : '',
    capabilities,
  };
}

function sanitizeHostMeta(raw: unknown): HostMeta {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    return {};
  }
  const obj = raw as Record<string, unknown>;
  const out: HostMeta = {};
  if (typeof obj.version === 'string') {
    out.version = obj.version.slice(0, 32);
  }
  if (typeof obj.acpReady === 'boolean') {
    out.acpReady = obj.acpReady;
  }
  if (typeof obj.sharedServer === 'boolean') {
    out.sharedServer = obj.sharedServer;
  }
  if (typeof obj.defaultMode === 'string') {
    out.defaultMode = obj.defaultMode.slice(0, 32);
  }
  if (
    typeof obj.agents === 'object' &&
    obj.agents !== null &&
    !Array.isArray(obj.agents)
  ) {
    const agents: Record<string, AgentProviderHealth> = {};
    for (const [k, v] of Object.entries(obj.agents as Record<string, unknown>)) {
      const clean = sanitizeAgentProviderHealth(k, v);
      if (clean) {
        agents[clean.agentType] = clean;
      }
    }
    if (Object.keys(agents).length > 0) {
      out.agents = agents;
    }
  }
  return out;
}

function sanitizeStreamingDraft(raw: unknown): StreamingDraft | null {
  if (typeof raw !== 'object' || raw === null) {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  if (typeof obj.contentMd !== 'string' || typeof obj.updatedAt !== 'string') {
    return null;
  }
  const statusStr = typeof obj.status === 'string' ? obj.status : 'streaming';
  const status = isMessageStatus(statusStr) ? statusStr : 'streaming';
  return {
    commandId: typeof obj.commandId === 'string' ? obj.commandId : undefined,
    promptText: typeof obj.promptText === 'string' ? obj.promptText : undefined,
    contentMd: obj.contentMd,
    tools: sanitizeTools(obj.tools),
    status,
    updatedAt: obj.updatedAt,
  };
}

@Injectable()
export class BridgeService {
  private readonly logger = new Logger(BridgeService.name);
  private warnedHostDevFallback = false;

  constructor(
    @Inject(DRIZZLE_DATABASE) private readonly db: PostgresJsDatabase,
  ) {}

  private assertAllowedHost(hostId: string): void {
    const allowedHost = (process.env.BRIDGE_ALLOWED_HOST_ID ?? '').trim();
    if (!allowedHost) {
      const frameworkEnv = (process.env.FORCE_FRAMEWORK_ENVIRONMENT ?? '').toLowerCase();
      const isLocalDev =
        process.env.NODE_ENV === 'development' &&
        frameworkEnv !== 'online' &&
        frameworkEnv !== 'pre';
      if (!isLocalDev) {
        this.logger.error(
          'BRIDGE_ALLOWED_HOST_ID is not configured outside local development; rejecting OpenAPI bridge call.',
        );
        throw new ForbiddenException('服务端未配置授权主机标识（BRIDGE_ALLOWED_HOST_ID）');
      }
      if (!this.warnedHostDevFallback) {
        this.warnedHostDevFallback = true;
        this.logger.warn(
          'BRIDGE_ALLOWED_HOST_ID is unset in local development mode; accepting local dev hostId.',
        );
      }
      return;
    }
    if (hostId !== allowedHost) {
      this.logger.warn(`Rejected bridge OpenAPI request from unauthorized hostId=${hostId}`);
      throw new ForbiddenException('未授权的主机标识');
    }
  }

  private toIsoString(value: Date | string | null | undefined): string {
    if (!value) {
      return new Date(0).toISOString();
    }
    if (value instanceof Date) {
      return value.toISOString();
    }
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? new Date(0).toISOString() : parsed.toISOString();
  }

  private parseTimestamp(value: string | undefined): Date {
    if (!value) {
      return new Date();
    }
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? new Date() : parsed;
  }

  private isHostOnline(row: HostRow): boolean {
    return Date.now() - row.lastHeartbeatAt.getTime() <= HOST_ONLINE_THRESHOLD_MS;
  }

  private resolveSessionAgentType(
    row: Pick<SessionRow, 'agentType' | 'sessionId'>,
  ): AgentType {
    if (typeof row.agentType === 'string' && isAgentType(row.agentType)) {
      return row.agentType;
    }
    return extractAgentTypeFromSessionId(row.sessionId);
  }

  private normalizeSyncSessionId(
    rawSessionId: string,
    explicitAgentType?: AgentType,
  ): { sessionId: string; agentType: AgentType } {
    const trimmed = rawSessionId.trim();
    if (!isValidSessionId(trimmed)) {
      throw new BadRequestException(`sessionId 格式不合法: ${rawSessionId}`);
    }
    if (trimmed.includes(':')) {
      const colonIdx = trimmed.indexOf(':');
      const prefix = trimmed.slice(0, colonIdx);
      if (!isAgentType(prefix)) {
        throw new BadRequestException(`不支持的会话前缀: ${prefix}`);
      }
      if (explicitAgentType && explicitAgentType !== prefix) {
        throw new BadRequestException(
          `sessionId 前缀（${prefix}）与 agentType（${explicitAgentType}）不一致`,
        );
      }
      return { sessionId: trimmed, agentType: prefix };
    }
    const agentType: AgentType =
      explicitAgentType && isAgentType(explicitAgentType)
        ? explicitAgentType
        : 'agy';
    return { sessionId: `${agentType}:${trimmed}`, agentType };
  }

  private async findSessionRow(sessionId: string): Promise<SessionRow | null> {
    const allowedHost = (process.env.BRIDGE_ALLOWED_HOST_ID ?? '').trim();
    const queryById = async (candidateId: string): Promise<SessionRow | null> => {
      const conditions = [eq(bridgeSessions.sessionId, candidateId)];
      if (allowedHost) {
        conditions.push(eq(bridgeSessions.hostId, allowedHost));
      }
      const rows: SessionRow[] = await this.db
        .select()
        .from(bridgeSessions)
        .where(and(...conditions))
        .limit(1);
      return rows.length > 0 ? rows[0] : null;
    };

    const direct = await queryById(sessionId);
    if (direct) {
      return direct;
    }
    // 兼容旧版飞书卡片裸 UUID 深度链接：未命中裸行时透明回退查找 agy:<id>
    if (!sessionId.includes(':')) {
      return queryById(`agy:${sessionId}`);
    }
    return null;
  }

  private mapHost(row: HostRow): BridgeHostView {
    return {
      hostId: row.hostId,
      hostName: row.hostName || row.hostId,
      online: this.isHostOnline(row),
      activeTurns: row.activeTurns,
      lastHeartbeatAt: this.toIsoString(row.lastHeartbeatAt),
      meta: sanitizeHostMeta(row.metaJson),
    };
  }

  private mapSession(row: SessionRow): BridgeSessionView {
    const runState = isSessionRunState(row.runState) ? row.runState : 'idle';
    return {
      sessionId: row.sessionId,
      hostId: row.hostId,
      agentType: this.resolveSessionAgentType(row),
      capabilities: sanitizeCapabilities(row.capabilitiesJson),
      title: row.title || '(未命名会话)',
      workspace: row.workspace || '',
      runState,
      isPinned: row.isPinned,
      notifyEnabled: Boolean(row.notifyEnabled),
      stepCount: row.stepCount,
      lastSyncedStep: row.lastSyncedStep,
      lastPreview: row.lastPreview || '',
      pendingInteraction: sanitizePendingInteraction(row.pendingInteractionJson),
      streamingDraft: sanitizeStreamingDraft(row.streamingDraftJson),
      sourceUpdatedAt: this.toIsoString(row.sourceUpdatedAt),
    };
  }

  private async listNotifyEnabledSessionIds(hostId: string): Promise<string[]> {
    const rows: Pick<SessionRow, 'sessionId'>[] = await this.db
      .select({ sessionId: bridgeSessions.sessionId })
      .from(bridgeSessions)
      .where(
        and(
          eq(bridgeSessions.hostId, hostId),
          eq(bridgeSessions.notifyEnabled, true),
        ),
      );
    return rows.map((row: Pick<SessionRow, 'sessionId'>) => row.sessionId);
  }

  private mapMessage(row: MessageRow): BridgeMessageView {
    const role = isMessageRole(row.role) ? row.role : 'assistant';
    const status = isMessageStatus(row.status) ? row.status : 'done';
    const origin = isMessageOrigin(row.origin) ? row.origin : 'local';
    const media = sanitizeMedia(row.mediaJson);
    return {
      id: row.id,
      sessionId: row.sessionId,
      stepIndex: row.stepIndex,
      role,
      status,
      origin,
      contentMd: row.contentMd || '',
      tools: sanitizeTools(row.toolsJson),
      ...(media.length > 0 ? { media } : {}),
      truncated: row.truncated,
      sourceCreatedAt: this.toIsoString(row.sourceCreatedAt),
    };
  }

  private mapCommand(row: CommandRow): BridgeCommandView {
    const cmdType: CommandType = isCommandType(row.cmdType) ? row.cmdType : 'send_prompt';
    const status: CommandStatus = isCommandStatus(row.status) ? row.status : 'pending';
    const payload =
      row.payloadJson && typeof row.payloadJson === 'object'
        ? (row.payloadJson as CommandPayload)
        : {};
    return {
      id: row.id,
      hostId: row.hostId,
      sessionId: row.sessionId,
      agentType: this.resolveSessionAgentType(row),
      cmdType,
      payload,
      status,
      errorMsg: row.errorMsg || '',
      createdAt: this.toIsoString(row.createdAt),
      claimedAt: row.claimedAt ? this.toIsoString(row.claimedAt) : null,
      completedAt: row.completedAt ? this.toIsoString(row.completedAt) : null,
    };
  }

  private isCommandExpired(
    row: CommandRow,
    nowMs: number,
    busyPromptSessions?: ReadonlySet<string>,
    recentlyUnblockedSessions?: ReadonlySet<string>,
  ): boolean {
    if (row.status === 'pending') {
      if (row.cmdType === 'send_prompt') {
        if (busyPromptSessions?.has(row.sessionId)) {
          const refMs = Math.max(row.createdAt.getTime(), row.updatedAt.getTime());
          return nowMs - refMs > QUEUED_BEHIND_ACTIVE_TTL_MS;
        }
        if (recentlyUnblockedSessions?.has(row.sessionId)) {
          return false;
        }
        const refMs = Math.max(row.createdAt.getTime(), row.updatedAt.getTime());
        return nowMs - refMs > PENDING_COMMAND_TTL_MS;
      }
      return nowMs - row.createdAt.getTime() > PENDING_COMMAND_TTL_MS;
    }
    const claimedRef = (row.claimedAt ?? row.updatedAt ?? row.createdAt).getTime();
    if (row.cmdType !== 'send_prompt') {
      return nowMs - claimedRef > SHORT_COMMAND_TTL_MS;
    }
    if (row.status === 'claimed') {
      return nowMs - claimedRef > PROMPT_CLAIMED_TTL_MS;
    }
    if (row.status === 'running') {
      const runningRef = (row.updatedAt ?? row.claimedAt ?? row.createdAt).getTime();
      return nowMs - runningRef > PROMPT_RUNNING_TTL_MS;
    }
    return false;
  }

  /**
   * 惰性租约回收：按观察到的原始状态分桶条件更新，防止误杀并发已被认领/执行的指令；
   * 当阻塞中的活跃 send_prompt 刚结束或超时时，顺带刷新后续排队 pending 指令的起始计时窗口。
   */
  private async expireStaleCommands(scope?: {
    sessionId?: string;
    hostId?: string;
  }): Promise<void> {
    const conditions = [inArray(bridgeCommands.status, ACTIVE_COMMAND_STATUSES)];
    if (scope?.sessionId) {
      conditions.push(eq(bridgeCommands.sessionId, scope.sessionId));
    }
    if (scope?.hostId) {
      conditions.push(eq(bridgeCommands.hostId, scope.hostId));
    }

    const activeRows: CommandRow[] = await this.db
      .select()
      .from(bridgeCommands)
      .where(and(...conditions))
      .orderBy(asc(bridgeCommands.createdAt))
      .limit(50);

    if (activeRows.length === 0) {
      return;
    }

    const now = new Date();
    const nowMs = now.getTime();
    const busyPromptSessions = new Set<string>();
    const expiredBusyPromptSessions = new Set<string>();
    const pendingPromptSessions = new Set<string>();

    for (const row of activeRows) {
      if (row.cmdType !== 'send_prompt') {
        continue;
      }
      if (row.status === 'claimed' || row.status === 'running') {
        if (!this.isCommandExpired(row, nowMs)) {
          busyPromptSessions.add(row.sessionId);
        } else {
          expiredBusyPromptSessions.add(row.sessionId);
        }
      } else if (row.status === 'pending') {
        pendingPromptSessions.add(row.sessionId);
      }
    }

    // 对刚解除阻塞的会话（含本轮刚超时清理的前序 send_prompt）给予 PENDING_COMMAND_TTL_MS 宽限，
    // 防止排队 >90s 的 pending 指令在上一轮结束或超时瞬间被误杀
    const recentlyUnblockedSessions = new Set<string>(expiredBusyPromptSessions);
    const unblockedCheckList = Array.from(pendingPromptSessions).filter(
      (sid: string) =>
        !busyPromptSessions.has(sid) && !expiredBusyPromptSessions.has(sid),
    );
    if (unblockedCheckList.length > 0) {
      const graceCutoff = new Date(nowMs - PENDING_COMMAND_TTL_MS);
      const recentCompleted: Array<{ sessionId: string }> = await this.db
        .select({ sessionId: bridgeCommands.sessionId })
        .from(bridgeCommands)
        .where(
          and(
            inArray(bridgeCommands.sessionId, unblockedCheckList),
            eq(bridgeCommands.cmdType, 'send_prompt'),
            inArray(bridgeCommands.status, ['done', 'failed']),
            gte(bridgeCommands.completedAt, graceCutoff),
          ),
        );
      for (const r of recentCompleted) {
        recentlyUnblockedSessions.add(r.sessionId);
      }
    }

    const expiredByStatus = new Map<CommandStatus, string[]>();
    for (const row of activeRows) {
      if (!this.isCommandExpired(row, nowMs, busyPromptSessions, recentlyUnblockedSessions)) {
        continue;
      }
      const st: CommandStatus = isCommandStatus(row.status) ? row.status : 'pending';
      const bucket = expiredByStatus.get(st) ?? [];
      bucket.push(row.id);
      expiredByStatus.set(st, bucket);
    }

    let totalExpired = 0;
    for (const [observedStatus, ids] of expiredByStatus.entries()) {
      const res = await this.db
        .update(bridgeCommands)
        .set({
          status: 'failed',
          errorMsg: '指令超时或本机守护进程已断开，请重试',
          completedAt: now,
          updatedAt: now,
        })
        .where(
          and(
            inArray(bridgeCommands.id, ids),
            eq(bridgeCommands.status, observedStatus),
          ),
        )
        .returning({ id: bridgeCommands.id });
      totalExpired += res.length;
    }

    if (expiredBusyPromptSessions.size > 0) {
      await this.db
        .update(bridgeCommands)
        .set({ updatedAt: now })
        .where(
          and(
            inArray(bridgeCommands.sessionId, Array.from(expiredBusyPromptSessions)),
            eq(bridgeCommands.cmdType, 'send_prompt'),
            eq(bridgeCommands.status, 'pending'),
          ),
        );
    }

    if (totalExpired > 0) {
      this.logger.warn(`Expired ${totalExpired} stale bridge command(s).`);
    }
  }

  private async getPrimaryHost(): Promise<HostRow | null> {
    const allowedHost = (process.env.BRIDGE_ALLOWED_HOST_ID ?? '').trim();
    const rows: HostRow[] = allowedHost
      ? await this.db
          .select()
          .from(bridgeHosts)
          .where(eq(bridgeHosts.hostId, allowedHost))
          .limit(1)
      : await this.db
          .select()
          .from(bridgeHosts)
          .orderBy(desc(bridgeHosts.lastHeartbeatAt))
          .limit(1);
    return rows.length > 0 ? rows[0] : null;
  }

  private async requireSessionAndOnlineHost(
    sessionId: string,
  ): Promise<{ session: SessionRow; host: HostRow }> {
    const session: SessionRow | null = await this.findSessionRow(sessionId);

    if (!session) {
      throw new NotFoundException('未找到该会话，请返回列表刷新');
    }

    const hostRows: HostRow[] = await this.db
      .select()
      .from(bridgeHosts)
      .where(eq(bridgeHosts.hostId, session.hostId))
      .limit(1);

    if (hostRows.length === 0 || !this.isHostOnline(hostRows[0])) {
      throw new ConflictException('本机守护进程当前离线，暂不支持遥控指令');
    }
    return { session, host: hostRows[0] };
  }

  async getOverview(): Promise<BridgeOverviewResponse> {
    const hostRow: HostRow | null = await this.getPrimaryHost();
    if (!hostRow) {
      this.logger.warn(
        `getOverview: no host found (allowedHost=${(process.env.BRIDGE_ALLOWED_HOST_ID ?? '').trim() || 'unset'})`,
      );
      return { host: null, sessions: [] };
    }

    const priorityExpr = sql<number>`CASE
      WHEN ${bridgeSessions.runState} = 'waiting' OR ${bridgeSessions.pendingInteractionJson} IS NOT NULL THEN 3
      WHEN ${bridgeSessions.runState} = 'running' THEN 2
      WHEN ${bridgeSessions.isPinned} = true THEN 1
      ELSE 0
    END`;

    const sessionRows: SessionRow[] = await this.db
      .select()
      .from(bridgeSessions)
      .where(eq(bridgeSessions.hostId, hostRow.hostId))
      .orderBy(desc(priorityExpr), desc(bridgeSessions.sourceUpdatedAt))
      .limit(MAX_DISPLAY_SESSIONS);

    this.logger.log(
      `getOverview: host=${hostRow.hostId} online=${this.isHostOnline(hostRow)} sessions=${sessionRows.length}`,
    );

    return {
      host: this.mapHost(hostRow),
      sessions: sessionRows.map((row: SessionRow) => this.mapSession(row)),
    };
  }

  async getSessionDetail(sessionId: string): Promise<SessionDetailResponse> {
    const sessionRow: SessionRow | null = await this.findSessionRow(sessionId);

    if (!sessionRow) {
      throw new NotFoundException('未找到该会话');
    }
    const resolvedSessionId = sessionRow.sessionId;

    await this.expireStaleCommands({ sessionId: resolvedSessionId });

    const hostRows: HostRow[] = await this.db
      .select()
      .from(bridgeHosts)
      .where(eq(bridgeHosts.hostId, sessionRow.hostId))
      .limit(1);
    const hostRow: HostRow | null = hostRows.length > 0 ? hostRows[0] : null;

    const messageRows: MessageRow[] = await this.db
      .select()
      .from(bridgeMessages)
      .where(eq(bridgeMessages.sessionId, resolvedSessionId))
      .orderBy(desc(bridgeMessages.stepIndex))
      .limit(60);

    const orderedMessages: BridgeMessageView[] = messageRows
      .reverse()
      .map((row: MessageRow) => this.mapMessage(row));

    // 控制单次详情响应的累计内联媒体体积（由新到旧优先保留，避免 900ms 轮询引发多 MB 流量放大或超网关上限）
    let keptMediaMsgs = 0;
    let keptMediaChars = 0;
    for (let i = orderedMessages.length - 1; i >= 0; i -= 1) {
      const msg = orderedMessages[i];
      if (!msg.media || msg.media.length === 0) {
        continue;
      }
      const msgChars = msg.media.reduce(
        (acc: number, item: MessageMediaItem) => acc + item.dataUrl.length,
        0,
      );
      if (
        keptMediaMsgs >= MAX_RESPONSE_MEDIA_MESSAGES ||
        keptMediaChars + msgChars > MAX_RESPONSE_MEDIA_TOTAL_CHARS
      ) {
        delete msg.media;
        continue;
      }
      keptMediaMsgs += 1;
      keptMediaChars += msgChars;
    }

    const pendingRows: CommandRow[] = await this.db
      .select()
      .from(bridgeCommands)
      .where(
        and(
          eq(bridgeCommands.sessionId, resolvedSessionId),
          inArray(bridgeCommands.status, ACTIVE_COMMAND_STATUSES),
        ),
      )
      .orderBy(asc(bridgeCommands.createdAt))
      .limit(10);

    const failedSince = new Date(Date.now() - RECENT_FAILED_WINDOW_MS);
    const failedRows: CommandRow[] = await this.db
      .select()
      .from(bridgeCommands)
      .where(
        and(
          eq(bridgeCommands.sessionId, resolvedSessionId),
          eq(bridgeCommands.status, 'failed'),
          gte(bridgeCommands.completedAt, failedSince),
        ),
      )
      .orderBy(desc(bridgeCommands.completedAt))
      .limit(5);

    return {
      host: hostRow ? this.mapHost(hostRow) : null,
      session: this.mapSession(sessionRow),
      messages: orderedMessages,
      pendingCommands: pendingRows.map((row: CommandRow) => this.mapCommand(row)),
      recentFailedCommands: failedRows.map((row: CommandRow) => this.mapCommand(row)),
    };
  }

  private async enqueueSingletonCommand(
    hostId: string,
    sessionId: string,
    agentType: AgentType,
    cmdType: 'load_recent' | 'cancel_turn',
    payload: CommandPayload,
  ): Promise<BridgeCommandView> {
    await this.expireStaleCommands({ sessionId });

    const existing: CommandRow[] = await this.db
      .select()
      .from(bridgeCommands)
      .where(
        and(
          eq(bridgeCommands.sessionId, sessionId),
          eq(bridgeCommands.cmdType, cmdType),
          inArray(bridgeCommands.status, ACTIVE_COMMAND_STATUSES),
        ),
      )
      .limit(1);

    if (existing.length > 0) {
      return this.mapCommand(existing[0]);
    }

    try {
      const inserted: CommandRow[] = await this.db
        .insert(bridgeCommands)
        .values({
          hostId,
          sessionId,
          agentType,
          cmdType,
          payloadJson: payload,
          status: 'pending',
        })
        .returning();
      return this.mapCommand(inserted[0]);
    } catch (error: unknown) {
      if (!isPgUniqueViolation(error)) {
        throw error;
      }
      const raced: CommandRow[] = await this.db
        .select()
        .from(bridgeCommands)
        .where(
          and(
            eq(bridgeCommands.sessionId, sessionId),
            eq(bridgeCommands.cmdType, cmdType),
            inArray(bridgeCommands.status, ACTIVE_COMMAND_STATUSES),
          ),
        )
        .limit(1);
      if (raced.length > 0) {
        return this.mapCommand(raced[0]);
      }
      throw error;
    }
  }

  async requestRefreshSession(sessionId: string): Promise<CommandEnqueuedResponse> {
    const { session } = await this.requireSessionAndOnlineHost(sessionId);
    const command = await this.enqueueSingletonCommand(
      session.hostId,
      session.sessionId,
      this.resolveSessionAgentType(session),
      'load_recent',
      { limit: DEFAULT_RECENT_MESSAGES_LIMIT },
    );
    return { command };
  }

  async enqueuePrompt(
    sessionId: string,
    dto: SendPromptRequest,
  ): Promise<CommandEnqueuedResponse> {
    const trimmed = dto.text.trim();
    if (!trimmed) {
      throw new BadRequestException('指令内容不能为空');
    }
    const { session } = await this.requireSessionAndOnlineHost(sessionId);
    const capabilities = sanitizeCapabilities(session.capabilitiesJson);
    if (capabilities?.canSendPrompt === false) {
      throw new ConflictException('该会话当前为只读状态，本机未启用可遥控 CLI');
    }
    if (
      dto.mode &&
      capabilities &&
      capabilities.supportedModes.length > 0 &&
      !capabilities.supportedModes.includes(dto.mode)
    ) {
      throw new BadRequestException('当前会话不支持所选执行模式');
    }

    await this.expireStaleCommands({ sessionId: session.sessionId });

    const mode: ExecMode =
      dto.mode ?? capabilities?.supportedModes?.[0] ?? 'accept-edits';
    const agentType = this.resolveSessionAgentType(session);
    const insertedRow: CommandRow = await this.db.transaction(async (tx) => {
      await tx.execute(
        sql`SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(${session.sessionId}))`,
      );
      const activePrompts: CommandRow[] = await tx
        .select()
        .from(bridgeCommands)
        .where(
          and(
            eq(bridgeCommands.sessionId, session.sessionId),
            eq(bridgeCommands.cmdType, 'send_prompt'),
            inArray(bridgeCommands.status, ACTIVE_COMMAND_STATUSES),
          ),
        )
        .limit(MAX_ACTIVE_PROMPTS_PER_SESSION);

      if (activePrompts.length >= MAX_ACTIVE_PROMPTS_PER_SESSION) {
        throw new ConflictException('当前会话排队指令过多，请等待已发送指令完成');
      }

      const rows: CommandRow[] = await tx
        .insert(bridgeCommands)
        .values({
          hostId: session.hostId,
          sessionId: session.sessionId,
          agentType,
          cmdType: 'send_prompt',
          payloadJson: { text: trimmed, mode },
          status: 'pending',
        })
        .returning();
      return rows[0];
    });

    this.logger.log(
      `Enqueued send_prompt for session=${session.sessionId} agent=${agentType} mode=${mode}`,
    );
    return { command: this.mapCommand(insertedRow) };
  }

  async enqueueCancel(sessionId: string): Promise<CommandEnqueuedResponse> {
    const { session } = await this.requireSessionAndOnlineHost(sessionId);
    const capabilities = sanitizeCapabilities(session.capabilitiesJson);
    if (capabilities?.canCancel === false) {
      throw new ConflictException('当前会话暂不支持远程停止');
    }
    const command = await this.enqueueSingletonCommand(
      session.hostId,
      session.sessionId,
      this.resolveSessionAgentType(session),
      'cancel_turn',
      {},
    );
    this.logger.log(`Enqueued cancel_turn for session=${session.sessionId}`);
    return { command };
  }

  async enqueueInteractionResponse(
    sessionId: string,
    dto: RespondInteractionRequest,
  ): Promise<CommandEnqueuedResponse> {
    const { session } = await this.requireSessionAndOnlineHost(sessionId);
    await this.expireStaleCommands({ sessionId: session.sessionId });

    const activeInteraction = sanitizePendingInteraction(session.pendingInteractionJson);
    if (!activeInteraction || activeInteraction.requestId !== dto.requestId) {
      throw new ConflictException('该交互确认已过期或已处理');
    }

    const trimmedText = dto.text?.trim() || undefined;
    const validIds = new Set<string>(
      activeInteraction.options.map((o: InteractionOption) => o.id),
    );
    const cleanOptionId = dto.optionId?.trim() || undefined;
    const cleanOptionIds = Array.isArray(dto.optionIds)
      ? Array.from(
          new Set(
            dto.optionIds
              .map((id: string) => id.trim())
              .filter((id: string) => id.length > 0),
          ),
        )
      : [];

    if (activeInteraction.kind === 'permission') {
      if (!cleanOptionId || !validIds.has(cleanOptionId)) {
        throw new BadRequestException('请选择合法的权限确认选项');
      }
    } else if (activeInteraction.multiSelect) {
      if (cleanOptionId === 'cancel') {
        if (!validIds.has('cancel')) {
          throw new BadRequestException('无效的跳过/取消选项');
        }
      } else {
        if (cleanOptionId) {
          throw new BadRequestException('多选问题请通过选项集合提交');
        }
        for (const oid of cleanOptionIds) {
          if (oid === 'cancel' || !validIds.has(oid)) {
            throw new BadRequestException(`无效的多选选项: ${oid}`);
          }
        }
        if (trimmedText && !activeInteraction.allowFreeText) {
          throw new BadRequestException('当前问题不支持自由文本回复，请勾选选项');
        }
        if (cleanOptionIds.length === 0 && !trimmedText) {
          throw new BadRequestException('请至少勾选一个选项或输入自定义回复');
        }
      }
    } else {
      if (cleanOptionIds.length > 0) {
        throw new BadRequestException('单选问题不支持多选提交');
      }
      if (cleanOptionId) {
        if (!validIds.has(cleanOptionId)) {
          throw new BadRequestException('请选择合法的问题选项');
        }
      } else if (trimmedText) {
        if (
          activeInteraction.options.length > 0 &&
          activeInteraction.allowFreeText === false
        ) {
          throw new BadRequestException('当前问题不支持自由文本回复，请点选选项');
        }
      } else {
        throw new BadRequestException('请选择一个选项或输入回复内容');
      }
    }

    const existingRows: CommandRow[] = await this.db
      .select()
      .from(bridgeCommands)
      .where(
        and(
          eq(bridgeCommands.sessionId, session.sessionId),
          eq(bridgeCommands.cmdType, 'respond_interaction'),
          inArray(bridgeCommands.status, ACTIVE_COMMAND_STATUSES),
        ),
      )
      .limit(10);

    const dup = existingRows.find((row: CommandRow) => {
      const payload =
        row.payloadJson && typeof row.payloadJson === 'object'
          ? (row.payloadJson as CommandPayload)
          : {};
      return payload.requestId === dto.requestId;
    });
    if (dup) {
      return { command: this.mapCommand(dup) };
    }

    const payloadToInsert: CommandPayload = {
      requestId: dto.requestId,
    };
    if (cleanOptionId) {
      payloadToInsert.optionId = cleanOptionId;
    }
    if (activeInteraction.multiSelect && cleanOptionIds.length > 0 && cleanOptionId !== 'cancel') {
      payloadToInsert.optionIds = cleanOptionIds;
    }
    if (trimmedText && cleanOptionId !== 'cancel' && (activeInteraction.multiSelect || !cleanOptionId)) {
      payloadToInsert.text = trimmedText;
    }

    const inserted: CommandRow[] = await this.db
      .insert(bridgeCommands)
      .values({
        hostId: session.hostId,
        sessionId: session.sessionId,
        agentType: this.resolveSessionAgentType(session),
        cmdType: 'respond_interaction',
        payloadJson: payloadToInsert,
        status: 'pending',
      })
      .returning();

    this.logger.log(
      `Enqueued respond_interaction for session=${session.sessionId} req=${dto.requestId}`,
    );
    return { command: this.mapCommand(inserted[0]) };
  }

  async updateSessionNotify(
    sessionId: string,
    notifyEnabled: boolean,
  ): Promise<UpdateSessionNotifyResponse> {
    const existing: SessionRow | null = await this.findSessionRow(sessionId);
    if (!existing) {
      throw new NotFoundException('未找到该会话，请返回列表刷新');
    }

    const allowedHost = (process.env.BRIDGE_ALLOWED_HOST_ID ?? '').trim();
    const conditions = [eq(bridgeSessions.sessionId, existing.sessionId)];
    if (allowedHost) {
      conditions.push(eq(bridgeSessions.hostId, allowedHost));
    }
    const now = new Date();
    const updated: SessionRow[] = await this.db
      .update(bridgeSessions)
      .set({
        notifyEnabled,
        updatedAt: now,
      })
      .where(and(...conditions))
      .returning();

    if (updated.length === 0) {
      throw new NotFoundException('未找到该会话，请返回列表刷新');
    }
    this.logger.log(
      `Updated notifyEnabled=${notifyEnabled} for session=${existing.sessionId}`,
    );
    return { session: this.mapSession(updated[0]) };
  }

  async updatePendingCommand(
    sessionId: string,
    commandId: string,
    dto: UpdatePendingCommandRequest,
  ): Promise<CommandUpdatedResponse> {
    const trimmed = dto.text.trim();
    if (!trimmed) {
      throw new BadRequestException('指令内容不能为空');
    }
    const session: SessionRow | null = await this.findSessionRow(sessionId);
    if (!session) {
      throw new NotFoundException('未找到该会话，请返回列表刷新');
    }
    const capabilities = sanitizeCapabilities(session.capabilitiesJson);
    if (capabilities?.canSendPrompt === false) {
      throw new ConflictException('该会话当前为只读状态，本机未启用可遥控 CLI');
    }
    if (
      dto.mode &&
      capabilities &&
      capabilities.supportedModes.length > 0 &&
      !capabilities.supportedModes.includes(dto.mode)
    ) {
      throw new BadRequestException('当前会话不支持所选执行模式');
    }

    await this.expireStaleCommands({ sessionId: session.sessionId });

    const existingRows: CommandRow[] = await this.db
      .select()
      .from(bridgeCommands)
      .where(
        and(
          eq(bridgeCommands.id, commandId),
          eq(bridgeCommands.sessionId, session.sessionId),
          eq(bridgeCommands.hostId, session.hostId),
        ),
      )
      .limit(1);

    if (existingRows.length === 0) {
      throw new NotFoundException('未找到该排队指令');
    }
    const existing = existingRows[0];
    if (existing.cmdType !== 'send_prompt') {
      throw new BadRequestException('仅支持编辑排队中的对话指令');
    }
    if (existing.status !== 'pending') {
      throw new ConflictException(
        existing.status === 'claimed' || existing.status === 'running'
          ? '该指令已被本机认领执行，无法修改；如需中断请点右上角停止'
          : '该指令已结束，无法修改',
      );
    }

    const prevPayload =
      existing.payloadJson && typeof existing.payloadJson === 'object'
        ? (existing.payloadJson as CommandPayload)
        : {};
    const supportedModes =
      capabilities && capabilities.supportedModes.length > 0
        ? capabilities.supportedModes
        : null;
    const rawFallbackMode: ExecMode =
      typeof prevPayload.mode === 'string' && isExecMode(prevPayload.mode)
        ? prevPayload.mode
        : supportedModes?.[0] ?? 'accept-edits';
    const nextMode: ExecMode =
      dto.mode ??
      (supportedModes && !supportedModes.includes(rawFallbackMode)
        ? supportedModes[0]
        : rawFallbackMode);

    const now = new Date();
    const updated: CommandRow[] = await this.db
      .update(bridgeCommands)
      .set({
        payloadJson: { text: trimmed, mode: nextMode },
        updatedAt: now,
      })
      .where(
        and(
          eq(bridgeCommands.id, commandId),
          eq(bridgeCommands.sessionId, session.sessionId),
          eq(bridgeCommands.hostId, session.hostId),
          eq(bridgeCommands.cmdType, 'send_prompt'),
          eq(bridgeCommands.status, 'pending'),
        ),
      )
      .returning();

    if (updated.length === 0) {
      throw new ConflictException('该指令已被本机认领执行，无法修改');
    }
    this.logger.log(
      `Updated pending send_prompt id=${commandId} for session=${session.sessionId} mode=${nextMode}`,
    );
    return { command: this.mapCommand(updated[0]) };
  }

  async cancelPendingCommand(
    sessionId: string,
    commandId: string,
  ): Promise<CommandUpdatedResponse> {
    const session: SessionRow | null = await this.findSessionRow(sessionId);
    if (!session) {
      throw new NotFoundException('未找到该会话，请返回列表刷新');
    }

    const now = new Date();
    const updated: CommandRow[] = await this.db
      .update(bridgeCommands)
      .set({
        status: 'canceled',
        errorMsg: '',
        completedAt: now,
        updatedAt: now,
      })
      .where(
        and(
          eq(bridgeCommands.id, commandId),
          eq(bridgeCommands.sessionId, session.sessionId),
          eq(bridgeCommands.hostId, session.hostId),
          eq(bridgeCommands.cmdType, 'send_prompt'),
          eq(bridgeCommands.status, 'pending'),
        ),
      )
      .returning();

    if (updated.length > 0) {
      this.logger.log(
        `Canceled pending send_prompt id=${commandId} for session=${session.sessionId}`,
      );
      return { command: this.mapCommand(updated[0]) };
    }

    const existingRows: CommandRow[] = await this.db
      .select()
      .from(bridgeCommands)
      .where(
        and(
          eq(bridgeCommands.id, commandId),
          eq(bridgeCommands.sessionId, session.sessionId),
          eq(bridgeCommands.hostId, session.hostId),
        ),
      )
      .limit(1);

    if (existingRows.length === 0) {
      throw new NotFoundException('未找到该排队指令');
    }
    const existing = existingRows[0];
    if (existing.cmdType !== 'send_prompt') {
      throw new BadRequestException('仅支持撤回排队中的对话指令');
    }
    if (existing.status === 'canceled') {
      return { command: this.mapCommand(existing) };
    }
    throw new ConflictException(
      existing.status === 'claimed' || existing.status === 'running'
        ? '该指令已被本机认领执行，无法撤回；如需中断请点右上角停止'
        : '该指令已结束，无需撤回',
    );
  }

  /* ==================== OpenAPI (Local Daemon -> Cloud) ==================== */

  async handleDaemonSync(dto: BridgeSyncRequest): Promise<BridgeSyncResponse> {
    this.assertAllowedHost(dto.hostId);
    const now = new Date();
    const cleanMeta = dto.meta ? sanitizeHostMeta(dto.meta) : undefined;

    await this.db
      .insert(bridgeHosts)
      .values({
        hostId: dto.hostId,
        hostName: dto.hostName || dto.hostId,
        status: 'online',
        activeTurns: dto.activeTurns,
        lastHeartbeatAt: now,
        metaJson: cleanMeta ?? {},
        updatedAt: now,
      })
      .onConflictDoUpdate({
        target: bridgeHosts.hostId,
        set: {
          hostName: dto.hostName || dto.hostId,
          status: 'online',
          activeTurns: dto.activeTurns,
          lastHeartbeatAt: now,
          metaJson: cleanMeta
            ? sql`COALESCE(${bridgeHosts.metaJson}, '{}'::jsonb) || ${JSON.stringify(cleanMeta)}::jsonb`
            : bridgeHosts.metaJson,
          updatedAt: now,
        },
      });

    const rawSessions: BridgeSessionSyncItem[] = dto.sessions ?? [];
    const rawToCanonicalSessionId = new Map<string, string>();
    const normalizedSessions: Array<{
      item: BridgeSessionSyncItem;
      sessionId: string;
      agentType: AgentType;
    }> = rawSessions.map((item: BridgeSessionSyncItem) => {
      const normalized = this.normalizeSyncSessionId(item.sessionId, item.agentType);
      rawToCanonicalSessionId.set(item.sessionId, normalized.sessionId);
      return {
        item,
        sessionId: normalized.sessionId,
        agentType: normalized.agentType,
      };
    });

    let syncedSessionsCount = 0;

    if (normalizedSessions.length > 0) {
      syncedSessionsCount = await this.db.transaction(async (tx) => {
        const sessionIds = Array.from(
          new Set(normalizedSessions.map((entry) => entry.sessionId)),
        );
        const existingRows: SessionRow[] = await tx
          .select()
          .from(bridgeSessions)
          .where(inArray(bridgeSessions.sessionId, sessionIds))
          .orderBy(asc(bridgeSessions.sessionId))
          .for('update');
        const existingMap = new Map<string, SessionRow>();
        for (const row of existingRows) {
          existingMap.set(row.sessionId, row);
        }

        // 同批次按 canonical sessionId 去重（保留后者），防止单批重复键触发 PG 21000
        const dedupedSessions = new Map<string, typeof bridgeSessions.$inferInsert>();
        for (const { item, sessionId, agentType } of normalizedSessions) {
          const prev = existingMap.get(sessionId);
          if (prev && prev.hostId !== dto.hostId) {
            throw new ForbiddenException(`会话 ${sessionId} 归属其他主机，禁止覆盖`);
          }
          const prevInBatch = dedupedSessions.get(sessionId);

          const isTerminalState = item.runState === 'idle' || item.runState === 'error';
          const nextPendingInteraction = isTerminalState
            ? null
            : item.pendingInteraction !== undefined
              ? item.pendingInteraction
              : (prevInBatch?.pendingInteractionJson ?? prev?.pendingInteractionJson ?? null);
          const nextStreamingDraft = isTerminalState
            ? null
            : item.streamingDraft !== undefined
              ? item.streamingDraft
              : (prevInBatch?.streamingDraftJson ?? prev?.streamingDraftJson ?? null);
          const nextCapabilities =
            item.capabilities !== undefined
              ? sanitizeCapabilities(item.capabilities)
              : prevInBatch?.capabilitiesJson !== undefined
                ? sanitizeCapabilities(prevInBatch.capabilitiesJson)
                : sanitizeCapabilities(prev?.capabilitiesJson);

          dedupedSessions.set(sessionId, {
            sessionId,
            hostId: dto.hostId,
            agentType,
            title: item.title,
            workspace: item.workspace,
            runState: item.runState,
            isPinned: item.isPinned ?? prevInBatch?.isPinned ?? prev?.isPinned ?? false,
            stepCount: item.stepCount ?? prevInBatch?.stepCount ?? prev?.stepCount ?? 0,
            lastSyncedStep: Math.max(
              prev?.lastSyncedStep ?? -1,
              prevInBatch?.lastSyncedStep ?? -1,
              item.lastSyncedStep ?? -1,
            ),
            lastPreview:
              typeof item.lastPreview === 'string' && item.lastPreview.length > 0
                ? item.lastPreview
                : (prevInBatch?.lastPreview ?? prev?.lastPreview ?? ''),
            pendingInteractionJson: nextPendingInteraction,
            streamingDraftJson: nextStreamingDraft,
            capabilitiesJson: nextCapabilities,
            sourceUpdatedAt: this.parseTimestamp(item.sourceUpdatedAt),
            updatedAt: now,
          });
        }

        const valuesToUpsert = Array.from(dedupedSessions.values());
        let upserted = 0;

        if (valuesToUpsert.length > 0) {
          await tx
            .insert(bridgeSessions)
            .values(valuesToUpsert)
            .onConflictDoUpdate({
              target: bridgeSessions.sessionId,
              set: {
                agentType: sql`excluded.agent_type`,
                title: sql`excluded.title`,
                workspace: sql`excluded.workspace`,
                runState: sql`excluded.run_state`,
                isPinned: sql`excluded.is_pinned`,
                stepCount: sql`excluded.step_count`,
                lastSyncedStep: sql`GREATEST(${bridgeSessions.lastSyncedStep}, excluded.last_synced_step)`,
                lastPreview: sql`excluded.last_preview`,
                pendingInteractionJson: sql`excluded.pending_interaction_json`,
                streamingDraftJson: sql`excluded.streaming_draft_json`,
                capabilitiesJson: sql`excluded.capabilities_json`,
                sourceUpdatedAt: sql`excluded.source_updated_at`,
                updatedAt: now,
              },
            });
          upserted = valuesToUpsert.length;
        }

        if (dto.replaceSessions === true) {
          const keepSessionIds = new Set<string>(
            normalizedSessions.map((entry) => entry.sessionId),
          );
          const hostSessions: SessionRow[] = await tx
            .select()
            .from(bridgeSessions)
            .where(eq(bridgeSessions.hostId, dto.hostId));
          // 保护已手动开启提醒的会话不被 top-N 窗口驱逐或冷启动/竞态窗口误删
          const staleSessionIds: string[] = hostSessions
            .filter(
              (row: SessionRow) =>
                !keepSessionIds.has(row.sessionId) && !row.notifyEnabled,
            )
            .map((row: SessionRow) => row.sessionId);

          if (staleSessionIds.length > 0) {
            await tx
              .delete(bridgeCommands)
              .where(
                and(
                  eq(bridgeCommands.hostId, dto.hostId),
                  inArray(bridgeCommands.sessionId, staleSessionIds),
                ),
              );
            await tx
              .delete(bridgeMessages)
              .where(inArray(bridgeMessages.sessionId, staleSessionIds));
            await tx
              .delete(bridgeSessions)
              .where(
                and(
                  eq(bridgeSessions.hostId, dto.hostId),
                  inArray(bridgeSessions.sessionId, staleSessionIds),
                ),
              );
          }

          // 自愈僵尸 running 指令：排除本机仍在活跃执行/收尾的 activeCommandIds，彻底消除失败指令被误标 done 的竞态
          const orphanCutoff = new Date(now.getTime() - ORPHAN_RUNNING_RECONCILE_GRACE_MS);
          const activeCmdIds = Array.isArray(dto.activeCommandIds)
            ? dto.activeCommandIds
            : [];
          const idleSessionIds = normalizedSessions
            .filter((entry) => entry.item.runState === 'idle')
            .map((entry) => entry.sessionId);
          const errorSessionIds = normalizedSessions
            .filter((entry) => entry.item.runState === 'error')
            .map((entry) => entry.sessionId);

          if (idleSessionIds.length > 0) {
            const idleConds = [
              eq(bridgeCommands.hostId, dto.hostId),
              inArray(bridgeCommands.sessionId, idleSessionIds),
              eq(bridgeCommands.cmdType, 'send_prompt'),
              eq(bridgeCommands.status, 'running'),
              lte(bridgeCommands.updatedAt, orphanCutoff),
            ];
            if (activeCmdIds.length > 0) {
              idleConds.push(notInArray(bridgeCommands.id, activeCmdIds));
            }
            const reconciledIdle = await tx
              .update(bridgeCommands)
              .set({
                status: 'done',
                completedAt: now,
                updatedAt: now,
              })
              .where(and(...idleConds))
              .returning({ sessionId: bridgeCommands.sessionId });
            if (reconciledIdle.length > 0) {
              const sids = Array.from(new Set(reconciledIdle.map((r) => r.sessionId)));
              await tx
                .update(bridgeCommands)
                .set({ updatedAt: now })
                .where(
                  and(
                    eq(bridgeCommands.hostId, dto.hostId),
                    inArray(bridgeCommands.sessionId, sids),
                    eq(bridgeCommands.cmdType, 'send_prompt'),
                    eq(bridgeCommands.status, 'pending'),
                  ),
                );
            }
          }

          if (errorSessionIds.length > 0) {
            const errConds = [
              eq(bridgeCommands.hostId, dto.hostId),
              inArray(bridgeCommands.sessionId, errorSessionIds),
              eq(bridgeCommands.cmdType, 'send_prompt'),
              eq(bridgeCommands.status, 'running'),
              lte(bridgeCommands.updatedAt, orphanCutoff),
            ];
            if (activeCmdIds.length > 0) {
              errConds.push(notInArray(bridgeCommands.id, activeCmdIds));
            }
            const reconciledErr = await tx
              .update(bridgeCommands)
              .set({
                status: 'failed',
                errorMsg: '会话已进入异常状态，已自动收口残留执行记录',
                completedAt: now,
                updatedAt: now,
              })
              .where(and(...errConds))
              .returning({ sessionId: bridgeCommands.sessionId });
            if (reconciledErr.length > 0) {
              const sids = Array.from(new Set(reconciledErr.map((r) => r.sessionId)));
              await tx
                .update(bridgeCommands)
                .set({ updatedAt: now })
                .where(
                  and(
                    eq(bridgeCommands.hostId, dto.hostId),
                    inArray(bridgeCommands.sessionId, sids),
                    eq(bridgeCommands.cmdType, 'send_prompt'),
                    eq(bridgeCommands.status, 'pending'),
                  ),
                );
            }
          }
        }

        return upserted;
      });
    }

    const rawMessages: BridgeMessageSyncItem[] = dto.messages ?? [];
    let syncedMessagesCount = 0;

    if (rawMessages.length > 0) {
      const normalizedMessages = rawMessages.map((msg: BridgeMessageSyncItem) => {
        const mappedSid =
          rawToCanonicalSessionId.get(msg.sessionId) ??
          this.normalizeSyncSessionId(msg.sessionId).sessionId;
        return { msg, sessionId: mappedSid };
      });
      const msgSessionIds = Array.from(
        new Set(normalizedMessages.map((entry) => entry.sessionId)),
      );
      const ownedRows: SessionRow[] = await this.db
        .select()
        .from(bridgeSessions)
        .where(
          and(
            inArray(bridgeSessions.sessionId, msgSessionIds),
            eq(bridgeSessions.hostId, dto.hostId),
          ),
        );
      const ownedSet = new Set<string>(
        ownedRows.map((row: SessionRow) => row.sessionId),
      );

      // 去重同批次中相同 (sessionId, stepIndex) 保留后者，避免 Postgres ON CONFLICT 同批次二次更新报错
      const deduped = new Map<string, typeof bridgeMessages.$inferInsert>();
      const maxStepBySession = new Map<string, number>();

      for (const { msg, sessionId } of normalizedMessages) {
        if (!ownedSet.has(sessionId)) {
          throw new ForbiddenException(`会话 ${sessionId} 不归属主机 ${dto.hostId}`);
        }
        const key = `${sessionId}:${msg.stepIndex}`;
        const cleanMedia =
          msg.media !== undefined ? sanitizeMedia(msg.media) : undefined;
        deduped.set(key, {
          sessionId,
          stepIndex: msg.stepIndex,
          role: msg.role,
          status: msg.status,
          origin: msg.origin,
          contentMd: msg.contentMd,
          toolsJson: msg.tools ?? [],
          mediaJson: cleanMedia && cleanMedia.length > 0 ? cleanMedia : null,
          truncated: msg.truncated ?? false,
          sourceCreatedAt: this.parseTimestamp(msg.sourceCreatedAt),
          updatedAt: now,
        });

        const prevMax = maxStepBySession.get(sessionId) ?? -1;
        if (msg.stepIndex > prevMax) {
          maxStepBySession.set(sessionId, msg.stepIndex);
        }
      }

      const msgValues = Array.from(deduped.values());
      if (msgValues.length > 0) {
        await this.db
          .insert(bridgeMessages)
          .values(msgValues)
          .onConflictDoUpdate({
            target: [bridgeMessages.sessionId, bridgeMessages.stepIndex],
            set: {
              role: sql`excluded.role`,
              status: sql`excluded.status`,
              origin: sql`excluded.origin`,
              contentMd: sql`excluded.content_md`,
              toolsJson: sql`excluded.tools_json`,
              mediaJson: sql`COALESCE(excluded.media_json, ${bridgeMessages.mediaJson})`,
              truncated: sql`excluded.truncated`,
              sourceCreatedAt: sql`excluded.source_created_at`,
              updatedAt: now,
            },
          });
        syncedMessagesCount = msgValues.length;
      }

      for (const [sid, maxStep] of maxStepBySession.entries()) {
        await this.db
          .update(bridgeSessions)
          .set({
            lastSyncedStep: sql`GREATEST(${bridgeSessions.lastSyncedStep}, ${maxStep})`,
            updatedAt: now,
          })
          .where(
            and(
              eq(bridgeSessions.sessionId, sid),
              eq(bridgeSessions.hostId, dto.hostId),
            ),
          );
      }
    }

    const notifyEnabledSessionIds = await this.listNotifyEnabledSessionIds(dto.hostId);

    return {
      ok: true,
      serverTime: now.toISOString(),
      syncedSessions: syncedSessionsCount,
      syncedMessages: syncedMessagesCount,
      notifyEnabledSessionIds,
    };
  }

  async claimCommands(
    dto: BridgeClaimCommandsRequest,
  ): Promise<BridgeClaimCommandsResponse> {
    this.assertAllowedHost(dto.hostId);
    const limit = dto.limit ?? 5;
    const now = new Date();

    await this.expireStaleCommands({ hostId: dto.hostId });

    await this.db
      .update(bridgeHosts)
      .set({ lastHeartbeatAt: now, status: 'online', updatedAt: now })
      .where(eq(bridgeHosts.hostId, dto.hostId));

    const claimed: BridgeCommandView[] = await this.db.transaction(async (tx) => {
      // 按 hostId 加事务级咨询锁，彻底消除并发 claimCommands 破坏同会话 send_prompt 串行认领的竞态
      // 注：使用 FROM pg_advisory_xact_lock(...) 返回 int4 而非 void，避免 postgres.js 对空 void 列触发 JSON.parse 异常
      await tx.execute(
        sql`SELECT 1 AS locked FROM pg_advisory_xact_lock(hashtext(${dto.hostId}))`,
      );

      // 同会话仅串行认领 1 条 send_prompt：当前轮执行期间，后续排队的指令保持 pending 供移动端随时编辑/撤回
      const busyPromptRows: Array<{ sessionId: string }> = await tx
        .select({ sessionId: bridgeCommands.sessionId })
        .from(bridgeCommands)
        .where(
          and(
            eq(bridgeCommands.hostId, dto.hostId),
            eq(bridgeCommands.cmdType, 'send_prompt'),
            inArray(bridgeCommands.status, CLAIMED_OR_RUNNING_STATUSES),
          ),
        );
      const busyPromptSessions = new Set<string>(
        busyPromptRows.map((r: { sessionId: string }) => r.sessionId),
      );
      const busyPromptList = Array.from(busyPromptSessions);

      // SQL 层直接过滤被阻塞会话的 send_prompt，并将控制指令（停止/审批/刷新）排在对话指令前，杜绝队头饿死
      const pendingConds = [
        eq(bridgeCommands.hostId, dto.hostId),
        eq(bridgeCommands.status, 'pending'),
      ];
      if (busyPromptList.length > 0) {
        const notBlocked = or(
          ne(bridgeCommands.cmdType, 'send_prompt'),
          notInArray(bridgeCommands.sessionId, busyPromptList),
        );
        if (notBlocked) {
          pendingConds.push(notBlocked);
        }
      }

      const priorityExpr = sql<number>`CASE WHEN ${bridgeCommands.cmdType} = 'send_prompt' THEN 1 ELSE 0 END`;
      const scanLimit = Math.min(50, Math.max(limit * 4, 20));
      const pendingRows: CommandRow[] = await tx
        .select()
        .from(bridgeCommands)
        .where(and(...pendingConds))
        .orderBy(asc(priorityExpr), asc(bridgeCommands.createdAt))
        .limit(scanLimit)
        .for('update', { skipLocked: true });

      const candidates: CommandRow[] = [];
      for (const row of pendingRows) {
        if (candidates.length >= limit) {
          break;
        }
        if (row.cmdType === 'send_prompt') {
          if (busyPromptSessions.has(row.sessionId)) {
            continue;
          }
          busyPromptSessions.add(row.sessionId);
        }
        candidates.push(row);
      }

      if (candidates.length === 0) {
        return [];
      }

      const candidateIds = candidates.map((c: CommandRow) => c.id);
      const updated: CommandRow[] = await tx
        .update(bridgeCommands)
        .set({
          status: 'claimed',
          claimedAt: now,
          updatedAt: now,
        })
        .where(
          and(
            inArray(bridgeCommands.id, candidateIds),
            eq(bridgeCommands.status, 'pending'),
          ),
        )
        .returning();

      const updatedById = new Map<string, CommandRow>();
      for (const row of updated) {
        updatedById.set(row.id, row);
      }
      return candidateIds
        .map((id: string) => updatedById.get(id))
        .filter((row: CommandRow | undefined): row is CommandRow => Boolean(row))
        .map((row: CommandRow) => this.mapCommand(row));
    });

    const notifyEnabledSessionIds = await this.listNotifyEnabledSessionIds(dto.hostId);
    return {
      commands: claimed,
      serverTime: now.toISOString(),
      notifyEnabledSessionIds,
    };
  }

  async ackCommand(dto: BridgeAckCommandRequest): Promise<BridgeAckCommandResponse> {
    this.assertAllowedHost(dto.hostId);
    const now = new Date();
    const isTerminal = dto.status === 'done' || dto.status === 'failed';

    const updated: CommandRow[] = await this.db.transaction(async (tx) => {
      const rows: CommandRow[] = await tx
        .update(bridgeCommands)
        .set({
          status: dto.status,
          errorMsg: dto.errorMsg ?? '',
          completedAt: isTerminal ? now : null,
          updatedAt: now,
        })
        .where(
          and(
            eq(bridgeCommands.id, dto.commandId),
            eq(bridgeCommands.hostId, dto.hostId),
            inArray(bridgeCommands.status, CLAIMED_OR_RUNNING_STATUSES),
          ),
        )
        .returning();

      // 当前轮 send_prompt 到达终态时，立即刷新同会话后续排队 pending 指令的 updatedAt，重启 90s 认领计时窗口
      if (rows.length > 0 && isTerminal && rows[0].cmdType === 'send_prompt') {
        await tx
          .update(bridgeCommands)
          .set({ updatedAt: now })
          .where(
            and(
              eq(bridgeCommands.hostId, dto.hostId),
              eq(bridgeCommands.sessionId, rows[0].sessionId),
              eq(bridgeCommands.cmdType, 'send_prompt'),
              eq(bridgeCommands.status, 'pending'),
            ),
          );
      }
      return rows;
    });

    if (updated.length === 0) {
      const existing: CommandRow[] = await this.db
        .select()
        .from(bridgeCommands)
        .where(
          and(
            eq(bridgeCommands.id, dto.commandId),
            eq(bridgeCommands.hostId, dto.hostId),
          ),
        )
        .limit(1);
      if (existing.length === 0) {
        throw new NotFoundException('未找到对应控制指令');
      }
      if (existing[0].status === dto.status && isTerminal) {
        return {
          ok: true,
          commandId: existing[0].id,
          status: dto.status,
        };
      }
      throw new ConflictException(`控制指令已处于终态（${existing[0].status}），不可覆盖`);
    }

    const row = updated[0];
    if (dto.status === 'done' && row.cmdType === 'respond_interaction') {
      const payload =
        row.payloadJson && typeof row.payloadJson === 'object'
          ? (row.payloadJson as CommandPayload)
          : {};
      const reqId = typeof payload.requestId === 'string' ? payload.requestId.trim() : '';
      if (reqId) {
        await this.db
          .update(bridgeSessions)
          .set({ pendingInteractionJson: null, updatedAt: now })
          .where(
            and(
              eq(bridgeSessions.sessionId, row.sessionId),
              eq(bridgeSessions.hostId, dto.hostId),
              sql`${bridgeSessions.pendingInteractionJson}->>'requestId' = ${reqId}`,
            ),
          );
      }
    }

    return {
      ok: true,
      commandId: row.id,
      status: isCommandStatus(row.status) ? row.status : dto.status,
    };
  }
}
