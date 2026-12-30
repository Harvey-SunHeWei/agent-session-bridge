BEGIN;

-- 1. bridge_hosts: 本机守护进程在线心跳与状态
CREATE TABLE IF NOT EXISTS bridge_hosts (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  host_id varchar(128) NOT NULL,
  host_name varchar(128) NOT NULL DEFAULT '',
  status varchar(32) NOT NULL DEFAULT 'online',
  active_turns integer NOT NULL DEFAULT 0,
  last_heartbeat_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  meta_json jsonb NOT NULL DEFAULT '{}'::jsonb,
  _created_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _created_by user_profile DEFAULT (
    CASE
      WHEN current_setting('app.user_id', TRUE) = '' THEN NULL
      ELSE concat('(', current_setting('app.user_id', TRUE), ')')::user_profile
    END
  ),
  _updated_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _updated_by user_profile DEFAULT (
    CASE
      WHEN current_setting('app.user_id', TRUE) = '' THEN NULL
      ELSE concat('(', current_setting('app.user_id', TRUE), ')')::user_profile
    END
  )
);

COMMENT ON COLUMN bridge_hosts.meta_json IS '@type { version?: string; acpReady?: boolean; defaultMode?: string }';
CREATE UNIQUE INDEX IF NOT EXISTS uk_bridge_hosts_host_id ON bridge_hosts (host_id);

ALTER TABLE bridge_hosts ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS service_role_bypass_policy ON bridge_hosts;
CREATE POLICY service_role_bypass_policy ON bridge_hosts TO service_role USING (true);
DROP POLICY IF EXISTS "已登录用户读写主机状态" ON bridge_hosts;
CREATE POLICY "已登录用户读写主机状态" ON bridge_hosts AS PERMISSIVE FOR ALL TO authenticated USING (true) WITH CHECK (true);

-- 2. bridge_sessions: 本机活跃及近期顶层 agy 会话
CREATE TABLE IF NOT EXISTS bridge_sessions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  session_id varchar(128) NOT NULL,
  host_id varchar(128) NOT NULL,
  title varchar(255) NOT NULL DEFAULT '',
  workspace varchar(512) NOT NULL DEFAULT '',
  run_state varchar(32) NOT NULL DEFAULT 'idle',
  is_pinned boolean NOT NULL DEFAULT false,
  step_count integer NOT NULL DEFAULT 0,
  last_synced_step integer NOT NULL DEFAULT -1,
  last_preview text NOT NULL DEFAULT '',
  pending_interaction_json jsonb,
  source_updated_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _created_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _created_by user_profile DEFAULT (
    CASE
      WHEN current_setting('app.user_id', TRUE) = '' THEN NULL
      ELSE concat('(', current_setting('app.user_id', TRUE), ')')::user_profile
    END
  ),
  _updated_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _updated_by user_profile DEFAULT (
    CASE
      WHEN current_setting('app.user_id', TRUE) = '' THEN NULL
      ELSE concat('(', current_setting('app.user_id', TRUE), ')')::user_profile
    END
  )
);

COMMENT ON COLUMN bridge_sessions.pending_interaction_json IS '@type { requestId: string; kind: "permission" | "question"; title: string; detail?: string; options: Array<{ id: string; label: string; kind?: string }> } | null';
CREATE UNIQUE INDEX IF NOT EXISTS uk_bridge_sessions_session_id ON bridge_sessions (session_id);
CREATE INDEX IF NOT EXISTS idx_bridge_sessions_host_updated ON bridge_sessions (host_id, source_updated_at DESC);

ALTER TABLE bridge_sessions ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS service_role_bypass_policy ON bridge_sessions;
CREATE POLICY service_role_bypass_policy ON bridge_sessions TO service_role USING (true);
DROP POLICY IF EXISTS "已登录用户读写会话" ON bridge_sessions;
CREATE POLICY "已登录用户读写会话" ON bridge_sessions AS PERMISSIVE FOR ALL TO authenticated USING (true) WITH CHECK (true);

-- 3. bridge_messages: 按需与增量同步的会话消息步骤
CREATE TABLE IF NOT EXISTS bridge_messages (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  session_id varchar(128) NOT NULL,
  step_index integer NOT NULL,
  role varchar(32) NOT NULL,
  status varchar(32) NOT NULL DEFAULT 'done',
  origin varchar(32) NOT NULL DEFAULT 'local',
  content_md text NOT NULL DEFAULT '',
  tools_json jsonb NOT NULL DEFAULT '[]'::jsonb,
  truncated boolean NOT NULL DEFAULT false,
  source_created_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _created_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _created_by user_profile DEFAULT (
    CASE
      WHEN current_setting('app.user_id', TRUE) = '' THEN NULL
      ELSE concat('(', current_setting('app.user_id', TRUE), ')')::user_profile
    END
  ),
  _updated_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _updated_by user_profile DEFAULT (
    CASE
      WHEN current_setting('app.user_id', TRUE) = '' THEN NULL
      ELSE concat('(', current_setting('app.user_id', TRUE), ')')::user_profile
    END
  )
);

COMMENT ON COLUMN bridge_messages.tools_json IS '@type Array<{ name: string; summary?: string; status?: string; outputPreview?: string }>';
CREATE UNIQUE INDEX IF NOT EXISTS uk_bridge_messages_session_step ON bridge_messages (session_id, step_index);
CREATE INDEX IF NOT EXISTS idx_bridge_messages_session_created ON bridge_messages (session_id, step_index DESC);

ALTER TABLE bridge_messages ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS service_role_bypass_policy ON bridge_messages;
CREATE POLICY service_role_bypass_policy ON bridge_messages TO service_role USING (true);
DROP POLICY IF EXISTS "已登录用户读写消息" ON bridge_messages;
CREATE POLICY "已登录用户读写消息" ON bridge_messages AS PERMISSIVE FOR ALL TO authenticated USING (true) WITH CHECK (true);

-- 4. bridge_commands: 手机端下发到本机的控制指令队列
CREATE TABLE IF NOT EXISTS bridge_commands (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  host_id varchar(128) NOT NULL,
  session_id varchar(128) NOT NULL,
  cmd_type varchar(32) NOT NULL,
  payload_json jsonb NOT NULL DEFAULT '{}'::jsonb,
  status varchar(32) NOT NULL DEFAULT 'pending',
  error_msg text NOT NULL DEFAULT '',
  claimed_at TIMESTAMP(3) WITH TIME ZONE,
  completed_at TIMESTAMP(3) WITH TIME ZONE,
  _created_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _created_by user_profile DEFAULT (
    CASE
      WHEN current_setting('app.user_id', TRUE) = '' THEN NULL
      ELSE concat('(', current_setting('app.user_id', TRUE), ')')::user_profile
    END
  ),
  _updated_at TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
  _updated_by user_profile DEFAULT (
    CASE
      WHEN current_setting('app.user_id', TRUE) = '' THEN NULL
      ELSE concat('(', current_setting('app.user_id', TRUE), ')')::user_profile
    END
  )
);

COMMENT ON COLUMN bridge_commands.payload_json IS '@type { text?: string; mode?: string; limit?: number; requestId?: string; optionId?: string }';
CREATE INDEX IF NOT EXISTS idx_bridge_commands_host_status ON bridge_commands (host_id, status, _created_at ASC);
CREATE INDEX IF NOT EXISTS idx_bridge_commands_session_created ON bridge_commands (session_id, _created_at DESC);

ALTER TABLE bridge_commands ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS service_role_bypass_policy ON bridge_commands;
CREATE POLICY service_role_bypass_policy ON bridge_commands TO service_role USING (true);
DROP POLICY IF EXISTS "已登录用户读写指令" ON bridge_commands;
CREATE POLICY "已登录用户读写指令" ON bridge_commands AS PERMISSIVE FOR ALL TO authenticated USING (true) WITH CHECK (true);

COMMIT;
