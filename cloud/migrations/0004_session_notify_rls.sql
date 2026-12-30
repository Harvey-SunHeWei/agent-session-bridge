-- 0004_session_notify_rls.sql
-- Allow authenticated owner (enforced by BridgeOwnerGuard + app.user_id) to update per-session notify_enabled toggle

DROP POLICY IF EXISTS "已登录用户更新会话提醒开关" ON bridge_sessions;
CREATE POLICY "已登录用户更新会话提醒开关" ON bridge_sessions
  AS PERMISSIVE FOR UPDATE TO authenticated
  USING (current_setting('app.user_id', true) <> '')
  WITH CHECK (current_setting('app.user_id', true) <> '');
