-- Stage A batch writer for public TikTok comment counts.
-- SECURITY INVOKER: the service_role caller performs the writes and bypasses RLS.
-- No client-facing role is allowed to execute this function.
CREATE OR REPLACE FUNCTION public.stage_a_update_public_counts(p_updates jsonb)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    item jsonb;
    campaign_uuid uuid;
    updated_id uuid;
    updated_ids uuid[] := ARRAY[]::uuid[];
    previous_value integer;
    count_value integer;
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

        campaign_uuid := (item->>'campaign_id')::uuid;
        previous_value := COALESCE((item->>'last_comment_count')::integer, 0);
        count_value := (item->>'total_comments_count')::integer;
        checked_value := (item->>'checked_at')::timestamptz;

        IF previous_value < 0 OR count_value < 0 THEN
            RAISE EXCEPTION 'Comment counts cannot be negative';
        END IF;

        -- Apply only if the cloud baseline still matches the baseline Stage A
        -- actually observed. This prevents an old retry from overwriting a
        -- newer independent update.
        UPDATE public.campaigns
           SET last_comment_count = previous_value,
               total_comments_count = count_value,
               change_detected = true
         WHERE id = campaign_uuid
           AND deleted_at IS NULL
           AND COALESCE(total_comments_count, 0) = previous_value
        RETURNING id INTO updated_id;

        IF FOUND THEN
            INSERT INTO public.campaign_comment_history
                (campaign_id, comment_count, checked_at)
            SELECT updated_id, count_value, checked_value
             WHERE NOT EXISTS (
                SELECT 1
                  FROM public.campaign_comment_history h
                 WHERE h.campaign_id = updated_id
                   AND h.checked_at = checked_value
             );

            updated_ids := array_append(updated_ids, updated_id);
        ELSE
            -- Idempotent retry: the same observation already committed. Do
            -- not reassert change_detected because Stage B may have acked it.
            IF EXISTS (
                SELECT 1
                  FROM public.campaigns c
                  JOIN public.campaign_comment_history h
                    ON h.campaign_id = c.id
                 WHERE c.id = campaign_uuid
                   AND c.deleted_at IS NULL
                   AND c.total_comments_count = count_value
                   AND h.comment_count = count_value
                   AND h.checked_at = checked_value
            ) THEN
                updated_ids := array_append(updated_ids, campaign_uuid);
            END IF;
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
