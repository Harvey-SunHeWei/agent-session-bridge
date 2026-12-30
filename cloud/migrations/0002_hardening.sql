BEGIN;

-- 1. 为 bridge_sessions 增加独立流式草稿列，彻底隔离流式输出与 canonical bridge_messages
ALTER TABLE bridge_sessions ADD COLUMN IF NOT EXISTS streaming_draft_json jsonb;
COMMENT ON COLUMN bridge_sessions.streaming_draft_json IS '@type { commandId?: string; promptText?: string; contentMd: string; tools: Array<{ name: string; summary?: string; status?: string; outputPreview?: string }>; status: "streaming" | "done" | "error" | "canceled"; updatedAt: string } | null';

-- 2. 为 load_recent / cancel_turn 活跃单态指令增加部分唯一索引，消除并发重复入队 TOCTOU
CREATE UNIQUE INDEX IF NOT EXISTS uk_bridge_commands_active_singleton
  ON bridge_commands (session_id, cmd_type)
  WHERE cmd_type IN ('load_recent', 'cancel_turn')
    AND status IN ('pending', 'claimed', 'running');

-- 3. 收紧 authenticated 角色 RLS 权限（禁止对 hosts/sessions/messages 写盘，禁止对 commands 删除，要求非空 app.user_id）
DROP POLICY IF EXISTS "已登录用户读写主机状态" ON bridge_hosts;
DROP POLICY IF EXISTS "已登录用户只读主机状态" ON bridge_hosts;
CREATE POLICY "已登录用户只读主机状态" ON bridge_hosts
  AS PERMISSIVE FOR SELECT TO authenticated
  USING (current_setting('app.user_id', true) <> '');

DROP POLICY IF EXISTS "已登录用户读写会话" ON bridge_sessions;
DROP POLICY IF EXISTS "已登录用户只读会话" ON bridge_sessions;
CREATE POLICY "已登录用户只读会话" ON bridge_sessions
  AS PERMISSIVE FOR SELECT TO authenticated
  USING (current_setting('app.user_id', true) <> '');

DROP POLICY IF EXISTS "已登录用户读写消息" ON bridge_messages;
DROP POLICY IF EXISTS "已登录用户只读消息" ON bridge_messages;
CREATE POLICY "已登录用户只读消息" ON bridge_messages
  AS PERMISSIVE FOR SELECT TO authenticated
  USING (current_setting('app.user_id', true) <> '');

DROP POLICY IF EXISTS "已登录用户读写指令" ON bridge_commands;
DROP POLICY IF EXISTS "已登录用户查看指令" ON bridge_commands;
CREATE POLICY "已登录用户查看指令" ON bridge_commands
  AS PERMISSIVE FOR SELECT TO authenticated
  USING (current_setting('app.user_id', true) <> '');
DROP POLICY IF EXISTS "已登录用户创建指令" ON bridge_commands;
CREATE POLICY "已登录用户创建指令" ON bridge_commands
  AS PERMISSIVE FOR INSERT TO authenticated
  WITH CHECK (current_setting('app.user_id', true) <> '');
DROP POLICY IF EXISTS "已登录用户超时回收指令" ON bridge_commands;
CREATE POLICY "已登录用户超时回收指令" ON bridge_commands
  AS PERMISSIVE FOR UPDATE TO authenticated
  USING (current_setting('app.user_id', true) <> '')
  WITH CHECK (current_setting('app.user_id', true) <> '');

COMMIT;
