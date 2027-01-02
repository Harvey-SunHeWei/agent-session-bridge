-- 0008_harden_bridge_commands_trigger.sql
-- Tighten the authenticated BEFORE UPDATE trigger on bridge_commands:
--   1. Only pending send_prompt rows may mutate payload_json (with valid non-empty text and allowed mode)
--      or transition to status='canceled'.
--   2. Control commands (respond_interaction, cancel_turn, load_recent) cannot have payload_json mutated
--      or be canceled by authenticated role.
--   3. Keep completed_at NULL while status='pending', and only permit error_msg changes when status='failed'.

BEGIN;

CREATE OR REPLACE FUNCTION enforce_bridge_commands_authenticated_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF current_user LIKE 'authenticated%' THEN
    IF NEW.id IS DISTINCT FROM OLD.id
      OR NEW.host_id IS DISTINCT FROM OLD.host_id
      OR NEW.session_id IS DISTINCT FROM OLD.session_id
      OR NEW.agent_type IS DISTINCT FROM OLD.agent_type
      OR NEW.cmd_type IS DISTINCT FROM OLD.cmd_type
      OR NEW.claimed_at IS DISTINCT FROM OLD.claimed_at
      OR NEW._created_at IS DISTINCT FROM OLD._created_at
      OR NEW._created_by IS DISTINCT FROM OLD._created_by
    THEN
      RAISE EXCEPTION 'authenticated role cannot modify immutable columns on bridge_commands';
    END IF;

    IF OLD.status = 'pending' THEN
      IF NEW.status = 'pending' THEN
        IF OLD.cmd_type IS DISTINCT FROM 'send_prompt' THEN
          RAISE EXCEPTION 'authenticated role may only update pending send_prompt commands';
        END IF;
        IF NEW.completed_at IS NOT NULL OR NEW.error_msg IS DISTINCT FROM OLD.error_msg THEN
          RAISE EXCEPTION 'authenticated role cannot set completed_at or error_msg while pending';
        END IF;
        IF NEW.payload_json IS DISTINCT FROM OLD.payload_json THEN
          IF NEW.payload_json IS NULL
            OR jsonb_typeof(NEW.payload_json) IS DISTINCT FROM 'object'
            OR NOT (NEW.payload_json ? 'text')
            OR jsonb_typeof(NEW.payload_json->'text') IS DISTINCT FROM 'string'
            OR length(btrim(COALESCE(NEW.payload_json->>'text', ''))) = 0
            OR length(COALESCE(NEW.payload_json->>'text', '')) > 20000
            OR (NEW.payload_json - 'text' - 'mode') IS DISTINCT FROM '{}'::jsonb
            OR (
              NEW.payload_json ? 'mode'
              AND (
                jsonb_typeof(NEW.payload_json->'mode') IS DISTINCT FROM 'string'
                OR COALESCE(NEW.payload_json->>'mode', '') NOT IN ('accept-edits', 'plan')
              )
            )
          THEN
            RAISE EXCEPTION 'authenticated role invalid send_prompt payload_json';
          END IF;
        END IF;
      ELSIF NEW.status = 'canceled' THEN
        IF OLD.cmd_type IS DISTINCT FROM 'send_prompt'
          OR NEW.payload_json IS DISTINCT FROM OLD.payload_json
          OR NEW.error_msg IS DISTINCT FROM OLD.error_msg
        THEN
          RAISE EXCEPTION 'authenticated role may only cancel pending send_prompt without mutating payload';
        END IF;
      ELSIF NEW.status = 'failed' THEN
        IF NEW.payload_json IS DISTINCT FROM OLD.payload_json THEN
          RAISE EXCEPTION 'authenticated role cannot mutate payload_json when expiring pending command';
        END IF;
      ELSE
        RAISE EXCEPTION 'authenticated role invalid status transition from pending: %', NEW.status;
      END IF;
    ELSIF OLD.status IN ('claimed', 'running') THEN
      IF NEW.status IS DISTINCT FROM 'failed' OR NEW.payload_json IS DISTINCT FROM OLD.payload_json THEN
        RAISE EXCEPTION 'authenticated role may only expire stale claimed/running commands to failed';
      END IF;
    ELSE
      RAISE EXCEPTION 'authenticated role cannot update terminal bridge_commands row';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_bridge_commands_auth_update_guard ON bridge_commands;
CREATE TRIGGER trg_bridge_commands_auth_update_guard
  BEFORE UPDATE ON bridge_commands
  FOR EACH ROW
  EXECUTE FUNCTION enforce_bridge_commands_authenticated_update();

COMMIT;
