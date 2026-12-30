-- 0005_harden_session_notify_rls.sql
-- Restrict authenticated UPDATE on bridge_sessions strictly to notify_enabled (+ audit timestamps),
-- preventing non-service_role callers from altering daemon-owned session metadata/interactions.

CREATE OR REPLACE FUNCTION enforce_bridge_sessions_authenticated_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF current_user LIKE 'authenticated%' THEN
    IF NEW.id IS DISTINCT FROM OLD.id
      OR NEW.session_id IS DISTINCT FROM OLD.session_id
      OR NEW.host_id IS DISTINCT FROM OLD.host_id
      OR NEW.title IS DISTINCT FROM OLD.title
      OR NEW.workspace IS DISTINCT FROM OLD.workspace
      OR NEW.run_state IS DISTINCT FROM OLD.run_state
      OR NEW.is_pinned IS DISTINCT FROM OLD.is_pinned
      OR NEW.step_count IS DISTINCT FROM OLD.step_count
      OR NEW.last_synced_step IS DISTINCT FROM OLD.last_synced_step
      OR NEW.last_preview IS DISTINCT FROM OLD.last_preview
      OR NEW.pending_interaction_json IS DISTINCT FROM OLD.pending_interaction_json
      OR NEW.streaming_draft_json IS DISTINCT FROM OLD.streaming_draft_json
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
