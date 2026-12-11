-- HubSpot deal worker: atomic queue claims and token-refresh coordination.
-- Baseline RPC migration already applied to the current Supabase project.
-- Existing installations should apply expire_aware_hubspot_deal_worker_claim.sql
-- separately after explicit approval; do not reapply this entire file.
--
-- All functions run as SECURITY INVOKER. The worker uses the server-side
-- service_role key, which bypasses RLS. EXECUTE is restricted to service_role.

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

CREATE OR REPLACE FUNCTION public.complete_comment_lead(
    p_lead_id uuid,
    p_claim_token uuid,
    p_hubspot_deal_id text
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $$
DECLARE
    affected integer;
BEGIN
    IF p_hubspot_deal_id IS NULL OR btrim(p_hubspot_deal_id) = '' THEN
        RAISE EXCEPTION 'p_hubspot_deal_id must not be empty';
    END IF;

    UPDATE public.comment_leads
       SET deal_status = 'created',
           hubspot_deal_id = p_hubspot_deal_id,
           processed_at = now(),
           claim_token = NULL,
           claimed_at = NULL,
           lease_expires_at = NULL,
           next_retry_at = NULL,
           last_error = NULL,
           error_message = NULL
     WHERE id = p_lead_id
       AND deal_status = 'processing'
       AND claim_token = p_claim_token
       AND lease_expires_at > now()
       AND deleted_at IS NULL;

    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected = 1;
END;
$$;

CREATE OR REPLACE FUNCTION public.fail_comment_lead(
    p_lead_id uuid,
    p_claim_token uuid,
    p_error text,
    p_retry_seconds integer DEFAULT 300,
    p_permanent boolean DEFAULT false
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $$
DECLARE
    affected integer;
    safe_error text;
BEGIN
    safe_error := left(COALESCE(NULLIF(btrim(p_error), ''), 'Unspecified worker error'), 1000);

    IF p_retry_seconds IS NULL OR p_retry_seconds < 1 OR p_retry_seconds > 2592000 THEN
        RAISE EXCEPTION 'p_retry_seconds must be between 1 and 2592000';
    END IF;

    UPDATE public.comment_leads
       SET deal_status = CASE WHEN p_permanent THEN 'failed' ELSE 'retry' END,
           retry_count = COALESCE(retry_count, 0) + 1,
           error_message = left(safe_error, 255),
           last_error = safe_error,
           next_retry_at = CASE
               WHEN p_permanent THEN NULL
               ELSE now() + make_interval(secs => p_retry_seconds)
           END,
           claim_token = NULL,
           claimed_at = NULL,
           lease_expires_at = NULL
     WHERE id = p_lead_id
       AND deal_status = 'processing'
       AND claim_token = p_claim_token
       AND lease_expires_at > now()
       AND deleted_at IS NULL;

    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected = 1;
END;
$$;

-- Acquire a per-portal token refresh lease. An abandoned lease can be reclaimed.
CREATE OR REPLACE FUNCTION public.claim_hubspot_token_refresh(
    p_portal_id text,
    p_lease_seconds integer DEFAULT 120
)
RETURNS TABLE (
    current_token_version integer,
    access_token jsonb,
    refresh_token jsonb,
    expires_at timestamptz,
    encryption_key_version integer,
    refresh_lease_started_at timestamptz
)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $$
BEGIN
    IF p_lease_seconds IS NULL OR p_lease_seconds < 60 OR p_lease_seconds > 600 THEN
        RAISE EXCEPTION 'p_lease_seconds must be between 60 and 600';
    END IF;

    RETURN QUERY
    UPDATE public.hubspot_accounts AS h
       SET is_refreshing = true,
           refresh_started_at = now()
     WHERE h.portal_id = p_portal_id
       AND (
            h.is_refreshing IS DISTINCT FROM true
            OR h.refresh_started_at IS NULL
            OR h.refresh_started_at <= now() - make_interval(secs => p_lease_seconds)
       )
    RETURNING h.token_version, h.access_token, h.refresh_token,
              h.expires_at, h.encryption_key_version, h.refresh_started_at;
END;
$$;

CREATE OR REPLACE FUNCTION public.save_hubspot_refreshed_tokens(
    p_portal_id text,
    p_expected_token_version integer,
    p_expected_refresh_started_at timestamptz,
    p_lease_seconds integer,
    p_access_token jsonb,
    p_refresh_token jsonb,
    p_expires_at timestamptz
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $$
DECLARE
    affected integer;
BEGIN
    IF p_access_token IS NULL OR p_expires_at IS NULL THEN
        RAISE EXCEPTION 'access token and expiry are required';
    END IF;
    IF p_lease_seconds IS NULL OR p_lease_seconds < 60 OR p_lease_seconds > 600 THEN
        RAISE EXCEPTION 'p_lease_seconds must be between 60 and 600';
    END IF;

    UPDATE public.hubspot_accounts
       SET access_token = p_access_token,
           refresh_token = COALESCE(p_refresh_token, refresh_token),
           expires_at = p_expires_at,
           token_version = COALESCE(token_version, 0) + 1,
           is_refreshing = false,
           refresh_started_at = NULL,
           updated_at = now()
     WHERE portal_id = p_portal_id
       AND token_version = p_expected_token_version
       AND is_refreshing = true
       AND refresh_started_at = p_expected_refresh_started_at
       AND refresh_started_at > now() - make_interval(secs => p_lease_seconds);

    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected = 1;
END;
$$;

CREATE OR REPLACE FUNCTION public.release_hubspot_token_refresh(
    p_portal_id text,
    p_expected_token_version integer,
    p_expected_refresh_started_at timestamptz,
    p_lease_seconds integer
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $$
DECLARE
    affected integer;
BEGIN
    IF p_lease_seconds IS NULL OR p_lease_seconds < 60 OR p_lease_seconds > 600 THEN
        RAISE EXCEPTION 'p_lease_seconds must be between 60 and 600';
    END IF;

    UPDATE public.hubspot_accounts
       SET is_refreshing = false,
           refresh_started_at = NULL
     WHERE portal_id = p_portal_id
       AND token_version = p_expected_token_version
       AND is_refreshing = true
       AND refresh_started_at = p_expected_refresh_started_at
       AND refresh_started_at > now() - make_interval(secs => p_lease_seconds);

    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected = 1;
END;
$$;

REVOKE EXECUTE ON FUNCTION public.claim_comment_leads(integer, integer) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.complete_comment_lead(uuid, uuid, text) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.fail_comment_lead(uuid, uuid, text, integer, boolean) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.claim_hubspot_token_refresh(text, integer) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.save_hubspot_refreshed_tokens(text, integer, timestamptz, integer, jsonb, jsonb, timestamptz) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.release_hubspot_token_refresh(text, integer, timestamptz, integer) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.claim_comment_leads(integer, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.complete_comment_lead(uuid, uuid, text) TO service_role;
GRANT EXECUTE ON FUNCTION public.fail_comment_lead(uuid, uuid, text, integer, boolean) TO service_role;
GRANT EXECUTE ON FUNCTION public.claim_hubspot_token_refresh(text, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.save_hubspot_refreshed_tokens(text, integer, timestamptz, integer, jsonb, jsonb, timestamptz) TO service_role;
GRANT EXECUTE ON FUNCTION public.release_hubspot_token_refresh(text, integer, timestamptz, integer) TO service_role;
