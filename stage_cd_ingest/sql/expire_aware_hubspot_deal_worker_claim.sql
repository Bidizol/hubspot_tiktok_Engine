-- Make the existing HubSpot deal queue claim RPC expiry-aware.
-- Apply only after reviewing and approving this live schema change.

CREATE OR REPLACE FUNCTION public.claim_comment_leads(
    p_limit integer DEFAULT 50,
    p_lease_seconds integer DEFAULT 300
)
RETURNS TABLE (
    lead_id uuid,
    campaign_id uuid,
    external_id text,
    portal_id text,
    tiktok_username text,
    comment_text text,
    matched_keyword text,
    retry_count integer,
    claim_token uuid,
    campaign_name text,
    campaign_url text
)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $$
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 300 THEN
        RAISE EXCEPTION 'p_limit must be between 1 and 300';
    END IF;

    IF p_lease_seconds IS NULL OR p_lease_seconds < 60 OR p_lease_seconds > 1800 THEN
        RAISE EXCEPTION 'p_lease_seconds must be between 60 and 1800';
    END IF;

    RETURN QUERY
    WITH candidates AS (
        SELECT l.id
          FROM public.comment_leads AS l
          JOIN public.campaigns AS c ON c.id = l.campaign_id
         WHERE l.deleted_at IS NULL
           AND lower(trim(COALESCE(c.status, ''))) = 'active'
           AND c.deleted_at IS NULL
           AND (c.expire_date IS NULL OR c.expire_date > now())
           AND (
                (
                    l.deal_status IN ('pending', 'retry')
                    AND (l.next_retry_at IS NULL OR l.next_retry_at <= now())
                )
                OR
                (
                    l.deal_status = 'processing'
                    AND (
                        l.lease_expires_at IS NULL
                        OR l.lease_expires_at <= now()
                    )
                )
           )
         ORDER BY l.created_at, l.id
         LIMIT p_limit
         FOR UPDATE OF l SKIP LOCKED
    ),
    claimed AS (
        UPDATE public.comment_leads AS l
           SET deal_status = 'processing',
               claim_token = gen_random_uuid(),
               claimed_at = now(),
               lease_expires_at = now() + make_interval(secs => p_lease_seconds),
               last_error = NULL
          FROM candidates AS x
         WHERE l.id = x.id
        RETURNING l.*
    )
    SELECT
        cl.id,
        cl.campaign_id,
        cl.external_id,
        c.portal_id,
        cl.tiktok_username,
        cl.comment_text,
        cl.matched_keyword,
        cl.retry_count,
        cl.claim_token,
        c.name,
        c.url
      FROM claimed AS cl
      JOIN public.campaigns AS c ON c.id = cl.campaign_id
     ORDER BY cl.created_at, cl.id;
END;
$$;
