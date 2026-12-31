/* eslint-disable */
/** auto generated, do not edit */
import { sql } from 'drizzle-orm';
import { boolean, index, integer, jsonb, pgTable, text, uniqueIndex, uuid, varchar, customType } from "drizzle-orm/pg-core"

export const customTimestamptz = customType<{
  data: Date;
  driverData: string;
  config: { precision?: number };
}>({
  dataType(config) {
    const precision = typeof config?.precision !== 'undefined'
      ? ` (${config.precision})`
      : '';
    return `timestamptz${precision}`;
  },
  toDriver(value: Date | string | number) {
    if (value == null) return value as any;
    if (typeof value === 'number') return new Date(value).toISOString();
    if (typeof value === 'string') return value;
    if (value instanceof Date) return value.toISOString();
    throw new Error('Invalid timestamp value');
  },
  fromDriver(value: string | Date): Date {
    if (value instanceof Date) return value;
    return new Date(value);
  },
});

export const userProfile = customType<{
  data: string;
  driverData: string;
}>({
  dataType() {
    return 'user_profile';
  },
  toDriver(value: string) {
    return sql`ROW(${value})::user_profile`;
  },
  fromDriver(value: string) {
    const [userId] = value.slice(1, -1).split(',');
    return userId.trim();
  },
});

export type FileAttachment = {
  bucket_id: string;
  file_path: string;
};

export const fileAttachment = customType<{
  data: FileAttachment;
  driverData: string;
}>({
  dataType() {
    return 'file_attachment';
  },
  toDriver(value: FileAttachment) {
    return sql`ROW(${value.bucket_id},${value.file_path})::file_attachment`;
  },
  fromDriver(value: string): FileAttachment {
    const [bucketId, filePath] = value.slice(1, -1).split(',');
    return { bucket_id: bucketId.trim(), file_path: filePath.trim() };
  },
});

export function escapeLiteral(str: string): string {
  return "'" + str.replace(/'/g, "''") + "'";
}

export const userProfileArray = customType<{
  data: string[];
  driverData: string;
}>({
  dataType() {
    return 'user_profile[]';
  },
  toDriver(value: string[]) {
    if (!value || value.length === 0) {
      return sql`'{}'::user_profile[]`;
    }
    const elements = value.map(id => `ROW(${escapeLiteral(id)})::user_profile`).join(',');
    return sql.raw(`ARRAY[${elements}]::user_profile[]`);
  },
  fromDriver(value: string): string[] {
    if (!value || value === '{}') return [];
    const inner = value.slice(1, -1);
    const matches = inner.match(/\([^)]*\)/g) || [];
    return matches.map(m => m.slice(1, -1).split(',')[0].trim());
  },
});

export const fileAttachmentArray = customType<{
  data: FileAttachment[];
  driverData: string;
}>({
  dataType() {
    return 'file_attachment[]';
  },
  toDriver(value: FileAttachment[]) {
    if (!value || value.length === 0) {
      return sql`'{}'::file_attachment[]`;
    }
    const elements = value.map(f =>
      `ROW(${escapeLiteral(f.bucket_id)},${escapeLiteral(f.file_path)})::file_attachment`
    ).join(',');
    return sql.raw(`ARRAY[${elements}]::file_attachment[]`);
  },
  fromDriver(value: string): FileAttachment[] {
    if (!value || value === '{}') return [];
    const inner = value.slice(1, -1);
    const matches = inner.match(/\([^)]*\)/g) || [];
    return matches.map(m => {
      const [bucketId, filePath] = m.slice(1, -1).split(',');
      return { bucket_id: bucketId.trim(), file_path: filePath.trim() };
    });
  },
});

export const bridgeCommands = pgTable("bridge_commands", {
  id: uuid("id").primaryKey().defaultRandom(),
  hostId: varchar("host_id", { length: 128 }).notNull(),
  sessionId: varchar("session_id", { length: 128 }).notNull(),
  agentType: varchar("agent_type", { length: 32 }).default('agy'),
  cmdType: varchar("cmd_type", { length: 32 }).notNull(),
  /**
   * @type { text?: string; mode?: string; limit?: number; requestId?: string; optionId?: string }
   */
  payloadJson: jsonb("payload_json").notNull().default('{}'),
  status: varchar("status", { length: 32 }).notNull().default('pending'),
  errorMsg: text("error_msg").notNull().default(''),
  claimedAt: customTimestamptz("claimed_at", { precision: 3 }),
  completedAt: customTimestamptz("completed_at", { precision: 3 }),
  // System field: Creation time (auto-filled, do not modify)
  createdAt: customTimestamptz("_created_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Creator (auto-filled, do not modify)
  createdBy: userProfile("_created_by").default(sql`CASE
    WHEN (current_setting('app.user_id'::text, true) = ''::text) THEN NULL`),
  // System field: Update time (auto-filled, do not modify)
  updatedAt: customTimestamptz("_updated_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Updater (auto-filled, do not modify)
  updatedBy: userProfile("_updated_by").default(sql`CASE
    WHEN (current_setting('app.user_id'::text, true) = ''::text) THEN NULL`),
}, (table) => [
  index("idx_bridge_commands_host_status").on(table.hostId, table.status, table.createdAt),
  index("idx_bridge_commands_session_created").on(table.sessionId, table.createdAt),
  uniqueIndex("uk_bridge_commands_active_singleton").on(table.sessionId, table.cmdType),
]);

export const bridgeMessages = pgTable("bridge_messages", {
  id: uuid("id").primaryKey().defaultRandom(),
  sessionId: varchar("session_id", { length: 128 }).notNull(),
  stepIndex: integer("step_index").notNull(),
  role: varchar("role", { length: 32 }).notNull(),
  status: varchar("status", { length: 32 }).notNull().default('done'),
  origin: varchar("origin", { length: 32 }).notNull().default('local'),
  contentMd: text("content_md").notNull().default(''),
  /**
   * @type Array<{ name: string; summary?: string; status?: string; outputPreview?: string }>
   */
  toolsJson: jsonb("tools_json").notNull().default('[]'),
  /**
   * @type Array<{ kind: "image" | "video_frame"; name: string; mimeType: "image/jpeg" | "image/png" | "image/webp"; dataUrl: string; width?: number; height?: number; timestampSec?: number; sourceVideo?: string }> | null
   */
  mediaJson: jsonb("media_json"),
  truncated: boolean("truncated").notNull().default(false),
  sourceCreatedAt: customTimestamptz("source_created_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Creation time (auto-filled, do not modify)
  createdAt: customTimestamptz("_created_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Creator (auto-filled, do not modify)
  createdBy: userProfile("_created_by").default(sql`CASE
    WHEN (current_setting('app.user_id'::text, true) = ''::text) THEN NULL`),
  // System field: Update time (auto-filled, do not modify)
  updatedAt: customTimestamptz("_updated_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Updater (auto-filled, do not modify)
  updatedBy: userProfile("_updated_by").default(sql`CASE
    WHEN (current_setting('app.user_id'::text, true) = ''::text) THEN NULL`),
}, (table) => [
  uniqueIndex("uk_bridge_messages_session_step").on(table.sessionId, table.stepIndex),
  index("idx_bridge_messages_session_created").on(table.sessionId, table.stepIndex),
]);

export const bridgeSessions = pgTable("bridge_sessions", {
  id: uuid("id").primaryKey().defaultRandom(),
  sessionId: varchar("session_id", { length: 128 }).notNull().unique(),
  hostId: varchar("host_id", { length: 128 }).notNull(),
  agentType: varchar("agent_type", { length: 32 }).default('agy'),
  title: varchar("title", { length: 255 }).notNull().default(''),
  workspace: varchar("workspace", { length: 512 }).notNull().default(''),
  runState: varchar("run_state", { length: 32 }).notNull().default('idle'),
  isPinned: boolean("is_pinned").notNull().default(false),
  stepCount: integer("step_count").notNull().default(0),
  lastSyncedStep: integer("last_synced_step").notNull().default(sql`'-1'::integer`),
  lastPreview: text("last_preview").notNull().default(''),
  /**
   * @type { requestId: string; kind: "permission" | "question"; title: string; detail?: string; options: Array<{ id: string; label: string; kind?: string }> }
   */
  pendingInteractionJson: jsonb("pending_interaction_json"),
  sourceUpdatedAt: customTimestamptz("source_updated_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  /**
   * @type { commandId?: string; promptText?: string; contentMd: string; tools: Array<{ name: string; summary?: string; status?: string; outputPreview?: string }>; status: "streaming" | "done" | "error" | "canceled"; updatedAt: string }
   */
  streamingDraftJson: jsonb("streaming_draft_json"),
  /**
   * @type { canSendPrompt: boolean; canCancel: boolean; canStreamDraft: boolean; canLiveSyncDesktop: boolean; canInteractPermission: boolean; canInteractMultiSelect: boolean; supportedModes: Array<"accept-edits" | "plan"> }
   */
  capabilitiesJson: jsonb("capabilities_json"),
  notifyEnabled: boolean("notify_enabled").default(false),
  // System field: Creation time (auto-filled, do not modify)
  createdAt: customTimestamptz("_created_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Creator (auto-filled, do not modify)
  createdBy: userProfile("_created_by").default(sql`CASE
    WHEN (current_setting('app.user_id'::text, true) = ''::text) THEN NULL`),
  // System field: Update time (auto-filled, do not modify)
  updatedAt: customTimestamptz("_updated_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Updater (auto-filled, do not modify)
  updatedBy: userProfile("_updated_by").default(sql`CASE
    WHEN (current_setting('app.user_id'::text, true) = ''::text) THEN NULL`),
}, (table) => [
  uniqueIndex("uk_bridge_sessions_session_id").on(table.sessionId),
  index("idx_bridge_sessions_host_updated").on(table.hostId, table.sourceUpdatedAt),
  index("idx_bridge_sessions_agent_type").on(table.hostId, table.agentType, table.sourceUpdatedAt),
]);

export const bridgeHosts = pgTable("bridge_hosts", {
  id: uuid("id").primaryKey().defaultRandom(),
  hostId: varchar("host_id", { length: 128 }).notNull().unique(),
  hostName: varchar("host_name", { length: 128 }).notNull().default(''),
  status: varchar("status", { length: 32 }).notNull().default('online'),
  activeTurns: integer("active_turns").notNull().default(0),
  lastHeartbeatAt: customTimestamptz("last_heartbeat_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  /**
   * @type { version?: string; acpReady?: boolean; defaultMode?: string }
   */
  metaJson: jsonb("meta_json").notNull().default('{}'),
  // System field: Creation time (auto-filled, do not modify)
  createdAt: customTimestamptz("_created_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Creator (auto-filled, do not modify)
  createdBy: userProfile("_created_by").default(sql`CASE
    WHEN (current_setting('app.user_id'::text, true) = ''::text) THEN NULL`),
  // System field: Update time (auto-filled, do not modify)
  updatedAt: customTimestamptz("_updated_at", { precision: 3 }).notNull().default(sql`CURRENT_TIMESTAMP`),
  // System field: Updater (auto-filled, do not modify)
  updatedBy: userProfile("_updated_by").default(sql`CASE
    WHEN (current_setting('app.user_id'::text, true) = ''::text) THEN NULL`),
}, (table) => [
  uniqueIndex("uk_bridge_hosts_host_id").on(table.hostId),
]);

// table aliases
export const bridgeCommandsTable = bridgeCommands;
export const bridgeHostsTable = bridgeHosts;
export const bridgeMessagesTable = bridgeMessages;
export const bridgeSessionsTable = bridgeSessions;
