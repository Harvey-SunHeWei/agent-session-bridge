-- 0003_session_notify_enabled.sql
-- Per-session independent AI reminder switch (default false / opt-in only)

ALTER TABLE bridge_sessions
  ADD COLUMN IF NOT EXISTS notify_enabled boolean DEFAULT false;

COMMENT ON COLUMN bridge_sessions.notify_enabled IS
  'Per-session Feishu AI reminder opt-in flag (default false)';
