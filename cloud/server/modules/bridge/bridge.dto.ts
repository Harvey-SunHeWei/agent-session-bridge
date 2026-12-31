import { Type } from 'class-transformer';
import {
  ArrayMaxSize,
  IsArray,
  IsBoolean,
  IsIn,
  IsInt,
  IsISO8601,
  IsNotEmpty,
  IsNumber,
  IsObject,
  IsOptional,
  IsString,
  IsUUID,
  Matches,
  Max,
  MaxLength,
  Min,
  ValidateNested,
} from 'class-validator';
import {
  AGENT_TYPES,
  ALLOWED_MEDIA_MIME_TYPES,
  EXEC_MODES,
  INTERACTION_KINDS,
  MEDIA_KINDS,
  MESSAGE_ORIGINS,
  MESSAGE_ROLES,
  MESSAGE_STATUSES,
  SESSION_ID_PATTERN,
  SESSION_RUN_STATES,
  type AgentCapabilities,
  type AgentProviderHealth,
  type AgentType,
  type AllowedMediaMimeType,
  type BridgeAckCommandRequest,
  type BridgeClaimCommandsRequest,
  type BridgeMessageSyncItem,
  type BridgeSessionSyncItem,
  type BridgeSyncRequest,
  type HostMeta,
  type InteractionOption,
  type MediaKind,
  type MessageMediaItem,
  type PendingInteraction,
  type RespondInteractionRequest,
  type SendPromptRequest,
  type StreamingDraft,
  type ToolCallItem,
  type UpdatePendingCommandRequest,
  type UpdateSessionNotifyRequest,
} from '@shared/api.interface';

const HOST_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const SAFE_IMAGE_DATA_URL_PATTERN =
  /^data:image\/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+=*$/;

export class MessageMediaItemDto implements MessageMediaItem {
  @IsString()
  @IsIn(MEDIA_KINDS)
  kind!: MediaKind;

  @IsString()
  @IsNotEmpty()
  @MaxLength(160)
  name!: string;

  @IsString()
  @IsIn(ALLOWED_MEDIA_MIME_TYPES)
  mimeType!: AllowedMediaMimeType;

  @IsString()
  @MaxLength(260000)
  @Matches(SAFE_IMAGE_DATA_URL_PATTERN, {
    message: 'media dataUrl 仅支持 base64 编码的 jpeg/png/webp 图片',
  })
  dataUrl!: string;

  @IsOptional()
  @IsInt()
  @Min(1)
  @Max(4096)
  width?: number;

  @IsOptional()
  @IsInt()
  @Min(1)
  @Max(4096)
  height?: number;

  @IsOptional()
  @IsNumber({ allowNaN: false, allowInfinity: false })
  @Min(0)
  @Max(86400)
  timestampSec?: number;

  @IsOptional()
  @IsString()
  @MaxLength(160)
  sourceVideo?: string;
}

export class ToolCallItemDto implements ToolCallItem {
  @IsString()
  @IsNotEmpty()
  @MaxLength(128)
  name!: string;

  @IsOptional()
  @IsString()
  @MaxLength(500)
  summary?: string;

  @IsOptional()
  @IsString()
  @MaxLength(32)
  status?: string;

  @IsOptional()
  @IsString()
  @MaxLength(2000)
  outputPreview?: string;
}

export class InteractionOptionDto implements InteractionOption {
  @IsString()
  @IsNotEmpty()
  @MaxLength(128)
  id!: string;

  @IsString()
  @IsNotEmpty()
  @MaxLength(255)
  label!: string;

  @IsOptional()
  @IsString()
  @MaxLength(64)
  kind?: string;
}

export class PendingInteractionDto implements PendingInteraction {
  @IsString()
  @IsNotEmpty()
  @MaxLength(128)
  requestId!: string;

  @IsString()
  @IsIn(INTERACTION_KINDS)
  kind!: 'permission' | 'question';

  @IsString()
  @IsNotEmpty()
  @MaxLength(300)
  title!: string;

  @IsOptional()
  @IsString()
  @MaxLength(2000)
  detail?: string;

  @IsArray()
  @ArrayMaxSize(10)
  @ValidateNested({ each: true })
  @Type(() => InteractionOptionDto)
  options!: InteractionOptionDto[];

  @IsOptional()
  @IsBoolean()
  multiSelect?: boolean;

  @IsOptional()
  @IsBoolean()
  allowFreeText?: boolean;

  @IsOptional()
  @IsString()
  @MaxLength(32)
  questionProgress?: string;
}

export class StreamingDraftDto implements StreamingDraft {
  @IsOptional()
  @IsString()
  @MaxLength(128)
  commandId?: string;

  @IsOptional()
  @IsString()
  @MaxLength(20000)
  promptText?: string;

  @IsString()
  @MaxLength(60000)
  contentMd!: string;

  @IsArray()
  @ArrayMaxSize(50)
  @ValidateNested({ each: true })
  @Type(() => ToolCallItemDto)
  tools!: ToolCallItemDto[];

  @IsString()
  @IsIn(MESSAGE_STATUSES)
  status!: 'streaming' | 'done' | 'error' | 'canceled';

  @IsISO8601()
  updatedAt!: string;
}

export class HostMetaDto implements HostMeta {
  @IsOptional()
  @IsString()
  @MaxLength(32)
  version?: string;

  @IsOptional()
  @IsBoolean()
  acpReady?: boolean;

  @IsOptional()
  @IsBoolean()
  sharedServer?: boolean;

  @IsOptional()
  @IsString()
  @MaxLength(32)
  defaultMode?: string;

  @IsOptional()
  @IsObject()
  agents?: Record<string, AgentProviderHealth>;
}

export class SendPromptDto implements SendPromptRequest {
  @IsString()
  @IsNotEmpty({ message: '请输入要发送给会话的指令' })
  @MaxLength(20000, { message: '单次消息长度不能超过 20000 字符' })
  text!: string;

  @IsOptional()
  @IsString()
  @IsIn(EXEC_MODES, { message: '执行模式仅支持 accept-edits 或 plan' })
  mode?: 'accept-edits' | 'plan';
}

export class UpdatePendingCommandDto implements UpdatePendingCommandRequest {
  @IsString()
  @IsNotEmpty({ message: '指令内容不能为空' })
  @MaxLength(20000, { message: '单次消息长度不能超过 20000 字符' })
  text!: string;

  @IsOptional()
  @IsString()
  @IsIn(EXEC_MODES, { message: '执行模式仅支持 accept-edits 或 plan' })
  mode?: 'accept-edits' | 'plan';
}

export class RespondInteractionDto implements RespondInteractionRequest {
  @IsString()
  @IsNotEmpty({ message: '缺少交互请求 ID' })
  @MaxLength(128)
  requestId!: string;

  @IsOptional()
  @IsString()
  @MaxLength(128)
  optionId?: string;

  @IsOptional()
  @IsArray()
  @ArrayMaxSize(10)
  @IsString({ each: true })
  @MaxLength(128, { each: true })
  optionIds?: string[];

  @IsOptional()
  @IsString()
  @MaxLength(10000)
  text?: string;
}

export class UpdateSessionNotifyDto implements UpdateSessionNotifyRequest {
  @IsBoolean({ message: 'notifyEnabled 必须是布尔值' })
  notifyEnabled!: boolean;
}

export class SessionSyncItemDto implements BridgeSessionSyncItem {
  @IsString()
  @Matches(SESSION_ID_PATTERN, { message: 'sessionId 必须是合法的会话标识' })
  sessionId!: string;

  @IsOptional()
  @IsString()
  @IsIn(AGENT_TYPES, { message: 'agentType 仅支持 agy、claude、codex 或 cursor' })
  agentType?: AgentType;

  @IsOptional()
  @IsObject()
  capabilities?: AgentCapabilities | null;

  @IsString()
  @MaxLength(255)
  title!: string;

  @IsString()
  @MaxLength(512)
  workspace!: string;

  @IsString()
  @IsIn(SESSION_RUN_STATES)
  runState!: 'idle' | 'running' | 'waiting' | 'error';

  @IsOptional()
  @IsBoolean()
  isPinned?: boolean;

  @IsOptional()
  @IsInt()
  @Min(0)
  stepCount?: number;

  @IsOptional()
  @IsInt()
  @Min(-1)
  lastSyncedStep?: number;

  @IsOptional()
  @IsString()
  @MaxLength(2000)
  lastPreview?: string;

  @IsOptional()
  @IsObject()
  @ValidateNested()
  @Type(() => PendingInteractionDto)
  pendingInteraction?: PendingInteractionDto | null;

  @IsOptional()
  @IsObject()
  @ValidateNested()
  @Type(() => StreamingDraftDto)
  streamingDraft?: StreamingDraftDto | null;

  @IsISO8601()
  sourceUpdatedAt!: string;
}

export class MessageSyncItemDto implements BridgeMessageSyncItem {
  @IsString()
  @Matches(SESSION_ID_PATTERN, { message: 'sessionId 必须是合法的会话标识' })
  sessionId!: string;

  @IsInt()
  @Min(0)
  stepIndex!: number;

  @IsString()
  @IsIn(MESSAGE_ROLES)
  role!: 'user' | 'assistant' | 'system';

  @IsString()
  @IsIn(MESSAGE_STATUSES)
  status!: 'streaming' | 'done' | 'error' | 'canceled';

  @IsString()
  @IsIn(MESSAGE_ORIGINS)
  origin!: 'local' | 'mobile';

  @IsString()
  @MaxLength(60000)
  contentMd!: string;

  @IsOptional()
  @IsArray()
  @ArrayMaxSize(50)
  @ValidateNested({ each: true })
  @Type(() => ToolCallItemDto)
  tools?: ToolCallItemDto[];

  @IsOptional()
  @IsArray()
  @ArrayMaxSize(6)
  @ValidateNested({ each: true })
  @Type(() => MessageMediaItemDto)
  media?: MessageMediaItemDto[];

  @IsOptional()
  @IsBoolean()
  truncated?: boolean;

  @IsISO8601()
  sourceCreatedAt!: string;
}

export class BridgeSyncDto implements BridgeSyncRequest {
  @IsString()
  @Matches(HOST_ID_PATTERN, { message: 'hostId 含非法字符' })
  hostId!: string;

  @IsString()
  @MaxLength(128)
  hostName!: string;

  @IsInt()
  @Min(0)
  activeTurns!: number;

  @IsOptional()
  @IsArray()
  @ArrayMaxSize(50)
  @IsUUID('all', { each: true, message: 'activeCommandIds 必须为合法 UUID 数组' })
  activeCommandIds?: string[];

  @IsOptional()
  @IsObject()
  @ValidateNested()
  @Type(() => HostMetaDto)
  meta?: HostMetaDto;

  @IsOptional()
  @IsArray()
  @ArrayMaxSize(50)
  @ValidateNested({ each: true })
  @Type(() => SessionSyncItemDto)
  sessions?: SessionSyncItemDto[];

  @IsOptional()
  @IsBoolean()
  replaceSessions?: boolean;

  @IsOptional()
  @IsArray()
  @ArrayMaxSize(60)
  @ValidateNested({ each: true })
  @Type(() => MessageSyncItemDto)
  messages?: MessageSyncItemDto[];
}

export class BridgeClaimCommandsDto implements BridgeClaimCommandsRequest {
  @IsString()
  @Matches(HOST_ID_PATTERN, { message: 'hostId 含非法字符' })
  hostId!: string;

  @IsOptional()
  @IsInt()
  @Min(1)
  @Max(20)
  limit?: number;
}

export class BridgeAckCommandDto implements BridgeAckCommandRequest {
  @IsString()
  @Matches(HOST_ID_PATTERN, { message: 'hostId 含非法字符' })
  hostId!: string;

  @IsUUID('all', { message: 'commandId 必须是合法 UUID' })
  commandId!: string;

  @IsString()
  @IsIn(['running', 'done', 'failed'] as const)
  status!: 'running' | 'done' | 'failed';

  @IsOptional()
  @IsString()
  @MaxLength(4000)
  errorMsg?: string;
}
