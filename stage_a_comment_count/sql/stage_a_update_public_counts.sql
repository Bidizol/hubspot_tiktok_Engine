-- Source snapshot of the live Stage A batch writer for public TikTok counts.
-- This file documents the production RPC; do not replay it against production
-- as a migration. Production already has this function and its grants.
-- SECURITY INVOKER: service_role performs writes and bypasses RLS.

CREATE OR REPLACE FUNCTION public.stage_a_update_public_counts(p_updates jsonb)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    changed_ids jsonb;
BEGIN
    IF jsonb_typeof(p_updates) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'p_updates must be a JSON array';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM jsonb_to_recordset(p_updates)
             AS item(
                 campaign_id uuid,
                 total_comments_count integer,
                 total_likes_count integer,
                 total_shared_count integer,
                 total_saved_count integer
             )
        WHERE campaign_id IS NULL
           OR total_comments_count IS NULL
           OR total_comments_count < 0
           OR total_likes_count < 0
           OR total_shared_count < 0
           OR total_saved_count < 0
    ) THEN
        RAISE EXCEPTION 'Each update requires campaign_id and a non-negative comments count; engagement counts, when supplied, must be non-negative';
    END IF;

    WITH updated AS (
        UPDATE public.campaigns AS c
           SET total_comments_count = item.total_comments_count,
               total_likes_count = COALESCE(item.total_likes_count, c.total_likes_count),
               total_shared_count = COALESCE(item.total_shared_count, c.total_shared_count),
               total_saved_count = COALESCE(item.total_saved_count, c.total_saved_count)
          FROM jsonb_to_recordset(p_updates)
               AS item(
                   campaign_id uuid,
                   total_comments_count integer,
                   total_likes_count integer,
                   total_shared_count integer,
                   total_saved_count integer
               )
         WHERE c.id = item.campaign_id
           AND c.deleted_at IS NULL
           AND (
               c.total_comments_count IS DISTINCT FROM item.total_comments_count
               OR (item.total_likes_count IS NOT NULL AND c.total_likes_count IS DISTINCT FROM item.total_likes_count)
               OR (item.total_shared_count IS NOT NULL AND c.total_shared_count IS DISTINCT FROM item.total_shared_count)
               OR (item.total_saved_count IS NOT NULL AND c.total_saved_count IS DISTINCT FROM item.total_saved_count)
           )
        RETURNING c.id
    )
    SELECT COALESCE(jsonb_agg(id), '[]'::jsonb)
      INTO changed_ids
      FROM updated;

    RETURN jsonb_build_object(
        'updated_ids', changed_ids,
        'updated_count', jsonb_array_length(changed_ids)
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.stage_a_update_public_counts(jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.stage_a_update_public_counts(jsonb)
    TO service_role;
