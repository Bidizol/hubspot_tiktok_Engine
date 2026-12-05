-- Stage A batch writer for public TikTok comment counts.
-- SECURITY INVOKER: calls execute with the caller's privileges. The Stage A
-- backend uses the Supabase service-role key; no client-facing role can execute.
CREATE OR REPLACE FUNCTION public.stage_a_update_public_counts(p_updates jsonb)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    item jsonb;
    updated_id uuid;
    updated_ids uuid[] := ARRAY[]::uuid[];
    count_value integer;
    previous_value integer;
    checked_value timestamptz;
BEGIN
    IF jsonb_typeof(p_updates) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'p_updates must be a JSON array';
    END IF;

    FOR item IN SELECT value FROM jsonb_array_elements(p_updates)
    LOOP
        IF item->>'campaign_id' IS NULL
           OR item->>'total_comments_count' IS NULL
           OR item->>'checked_at' IS NULL THEN
            RAISE EXCEPTION 'Each update requires campaign_id, total_comments_count and checked_at';
        END IF;

        previous_value := (item->>'last_comment_count')::integer;
        count_value := (item->>'total_comments_count')::integer;
        checked_value := (item->>'checked_at')::timestamptz;

        IF previous_value < 0 OR count_value < 0 THEN
            RAISE EXCEPTION 'Comment counts cannot be negative';
        END IF;

        UPDATE public.campaigns
           SET last_comment_count = previous_value,
               total_comments_count = count_value,
               change_detected = true
         WHERE id = (item->>'campaign_id')::uuid
           AND deleted_at IS NULL
        RETURNING id INTO updated_id;

        IF FOUND THEN
            INSERT INTO public.campaign_comment_history
                (campaign_id, comment_count, checked_at)
            VALUES
                (updated_id, count_value, checked_value);

            updated_ids := array_append(updated_ids, updated_id);
        END IF;
    END LOOP;

    RETURN jsonb_build_object(
        'updated_ids', to_jsonb(updated_ids),
        'updated_count', cardinality(updated_ids)
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.stage_a_update_public_counts(jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.stage_a_update_public_counts(jsonb)
    TO service_role;
