-- 0007_message_media.sql
-- 1. Add optional media_json column to bridge_messages for compressed image thumbnails
--    and video keyframe previews (nullable so dev->online migration succeeds on non-empty tables).
-- 2. Harden authenticated UPDATE on bridge_commands with a BEFORE UPDATE trigger pinning
--    immutable identity/routing columns and valid status transitions.

BEGIN;

ALTER TABLE bridge_messages
  ADD COLUMN IF NOT EXISTS media_json JSONB;

COMMENT ON COLUMN bridge_messages.media_json IS
  '@type Array<{ kind: "image" | "video_frame"; name: string; mimeType: "image/jpeg" | "image/png" | "image/webp"; dataUrl: string; width?: number; height?: number; timestampSec?: number; sourceVideo?: string }> | null';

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
      IF NEW.status NOT IN ('pending', 'canceled', 'failed') THEN
        RAISE EXCEPTION 'authenticated role invalid status transition from pending: %', NEW.status;
      END IF;
    ELSIF OLD.status IN ('claimed', 'running') THEN
      IF NEW.status <> 'failed' OR NEW.payload_json IS DISTINCT FROM OLD.payload_json THEN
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
