-- 0006_multi_agent.sql
-- Multi-agent support (agy, claude, codex, cursor) with 100% backward compatibility
-- for existing agy sessions and RLS policies.

BEGIN;

-- 1. Add agent_type (nullable with DEFAULT 'agy' so dev->online migration succeeds on non-empty tables)
--    and capabilities_json columns
ALTER TABLE bridge_sessions
  ADD COLUMN IF NOT EXISTS agent_type VARCHAR(32) DEFAULT 'agy';

ALTER TABLE bridge_sessions
  ADD COLUMN IF NOT EXISTS capabilities_json JSONB;

ALTER TABLE bridge_commands
  ADD COLUMN IF NOT EXISTS agent_type VARCHAR(32) DEFAULT 'agy';

COMMENT ON COLUMN bridge_sessions.agent_type IS
  'AI agent provider type: agy | claude | codex | cursor';
COMMENT ON COLUMN bridge_sessions.capabilities_json IS
  '@type { canSendPrompt: boolean; canCancel: boolean; canStreamDraft: boolean; canLiveSyncDesktop: boolean; canInteractPermission: boolean; canInteractMultiSelect: boolean; supportedModes: Array<"accept-edits" | "plan"> } | null';
COMMENT ON COLUMN bridge_commands.agent_type IS
  'AI agent provider type for command routing: agy | claude | codex | cursor';

-- 2. Index for per-agent session queries
CREATE INDEX IF NOT EXISTS idx_bridge_sessions_agent_type
  ON bridge_sessions (host_id, agent_type, source_updated_at DESC);

-- 3. Safe idempotent backfill of legacy bare UUID session_id rows (no ':') to 'agy:<id>'
UPDATE bridge_sessions AS s
SET session_id = 'agy:' || s.session_id
WHERE position(':' in s.session_id) = 0
  AND NOT EXISTS (
    SELECT 1
    FROM bridge_sessions AS target
    WHERE target.session_id = 'agy:' || s.session_id
  );

UPDATE bridge_messages AS m
SET session_id = 'agy:' || m.session_id
WHERE position(':' in m.session_id) = 0
  AND NOT EXISTS (
    SELECT 1
    FROM bridge_messages AS target
    WHERE target.session_id = 'agy:' || m.session_id
      AND target.step_index = m.step_index
  );

UPDATE bridge_commands AS c
SET session_id = 'agy:' || c.session_id
WHERE position(':' in c.session_id) = 0
  AND NOT EXISTS (
    SELECT 1
    FROM bridge_commands AS target
    WHERE target.session_id = 'agy:' || c.session_id
  );

-- 4. Keep 0005 authenticated UPDATE guard in sync with the new daemon-owned columns
--    so authenticated users may still only update notify_enabled (+ audit timestamps).
CREATE OR REPLACE FUNCTION enforce_bridge_sessions_authenticated_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF current_user LIKE 'authenticated%' THEN
    IF NEW.id IS DISTINCT FROM OLD.id
      OR NEW.session_id IS DISTINCT FROM OLD.session_id
      OR NEW.host_id IS DISTINCT FROM OLD.host_id
      OR NEW.agent_type IS DISTINCT FROM OLD.agent_type
      OR NEW.title IS DISTINCT FROM OLD.title
      OR NEW.workspace IS DISTINCT FROM OLD.workspace
      OR NEW.run_state IS DISTINCT FROM OLD.run_state
      OR NEW.is_pinned IS DISTINCT FROM OLD.is_pinned
      OR NEW.step_count IS DISTINCT FROM OLD.step_count
      OR NEW.last_synced_step IS DISTINCT FROM OLD.last_synced_step
      OR NEW.last_preview IS DISTINCT FROM OLD.last_preview
      OR NEW.pending_interaction_json IS DISTINCT FROM OLD.pending_interaction_json
      OR NEW.streaming_draft_json IS DISTINCT FROM OLD.streaming_draft_json
      OR NEW.capabilities_json IS DISTINCT FROM OLD.capabilities_json
      OR NEW.source_updated_at IS DISTINCT FROM OLD.source_updated_at
      OR NEW._created_at IS DISTINCT FROM OLD._created_at
      OR NEW._created_by IS DISTINCT FROM OLD._created_by
    THEN
      RAISE EXCEPTION 'authenticated role may only update notify_enabled on bridge_sessions';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_bridge_sessions_auth_update_guard ON bridge_sessions;
CREATE TRIGGER trg_bridge_sessions_auth_update_guard
  BEFORE UPDATE ON bridge_sessions
  FOR EACH ROW
  EXECUTE FUNCTION enforce_bridge_sessions_authenticated_update();

COMMIT;
