-- Stixy billing & catalog hardening migration (apply manually in Supabase SQL Editor)

-- 1. Enable RLS on all stixy_* tables (backend uses secret/service_role key only; deny anon/authenticated)
ALTER TABLE IF EXISTS public.stixy_templates ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.stixy_users ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.stixy_user_packs ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.stixy_invoices ENABLE ROW LEVEL SECURITY;

-- 2. Constraints & indexes on existing tables
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'stixy_users_credits_nonneg'
    ) THEN
        ALTER TABLE public.stixy_users
            ADD CONSTRAINT stixy_users_credits_nonneg CHECK (credits >= 0);
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'stixy_invoices_amount_pos'
    ) THEN
        ALTER TABLE public.stixy_invoices
            ADD CONSTRAINT stixy_invoices_amount_pos CHECK (amount > 0);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'stixy_invoices_status_chk'
    ) THEN
        ALTER TABLE public.stixy_invoices
            ADD CONSTRAINT stixy_invoices_status_chk CHECK (status IN ('pending', 'paid', 'expired'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'stixy_invoices_charge_id_key'
    ) THEN
        ALTER TABLE public.stixy_invoices
            ADD CONSTRAINT stixy_invoices_charge_id_key UNIQUE (charge_id);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_stixy_invoices_user_status
    ON public.stixy_invoices (user_id, status);

CREATE UNIQUE INDEX IF NOT EXISTS idx_stixy_user_packs_lower_name
    ON public.stixy_user_packs (user_id, lower(short_name));

-- 3. Credit reservations table for reserve -> Telegram -> commit / idempotent refund
CREATE TABLE IF NOT EXISTS public.stixy_pack_reservations (
    id uuid PRIMARY KEY,
    user_id bigint NOT NULL,
    short_name text NOT NULL,
    title text NOT NULL DEFAULT '',
    pack_type text NOT NULL DEFAULT 'emoji',
    status text NOT NULL DEFAULT 'reserved' CHECK (status IN ('reserved', 'committed', 'refunded')),
    created_at bigint NOT NULL,
    updated_at bigint NOT NULL
);

ALTER TABLE public.stixy_pack_reservations ENABLE ROW LEVEL SECURITY;

CREATE UNIQUE INDEX IF NOT EXISTS idx_stixy_pack_res_active
    ON public.stixy_pack_reservations (user_id, lower(short_name))
    WHERE status = 'reserved';

CREATE INDEX IF NOT EXISTS idx_stixy_pack_res_stale
    ON public.stixy_pack_reservations (status, created_at);

-- 4. Atomic RPC functions
CREATE OR REPLACE FUNCTION public.stixy_mark_invoice_paid(
    p_payload text,
    p_user_id bigint,
    p_currency text,
    p_amount int,
    p_charge_id text,
    p_now bigint
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_updated text;
BEGIN
    IF p_currency <> 'XTR' OR coalesce(p_charge_id, '') = '' THEN
        RETURN false;
    END IF;

    UPDATE public.stixy_invoices
    SET status = 'paid',
        charge_id = p_charge_id,
        paid_at = p_now
    WHERE payload = p_payload
      AND user_id = p_user_id
      AND amount = p_amount
      AND status = 'pending'
    RETURNING payload INTO v_updated;

    IF v_updated IS NULL THEN
        RETURN false;
    END IF;

    INSERT INTO public.stixy_users (user_id, credits, updated_at)
    VALUES (p_user_id, 1, p_now)
    ON CONFLICT (user_id) DO UPDATE
        SET credits = public.stixy_users.credits + 1,
            updated_at = EXCLUDED.updated_at;

    RETURN true;
EXCEPTION
    WHEN unique_violation THEN
        RETURN false;
END;
$$;

CREATE OR REPLACE FUNCTION public.stixy_grant_credits(
    p_user_id bigint,
    p_delta int,
    p_now bigint
) RETURNS int
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_credits int;
BEGIN
    INSERT INTO public.stixy_users (user_id, credits, updated_at)
    VALUES (p_user_id, GREATEST(0, p_delta), p_now)
    ON CONFLICT (user_id) DO UPDATE
        SET credits = GREATEST(0, public.stixy_users.credits + p_delta),
            updated_at = EXCLUDED.updated_at
    RETURNING credits INTO v_credits;

    RETURN v_credits;
END;
$$;

CREATE OR REPLACE FUNCTION public.stixy_reserve_pack_credit(
    p_user_id bigint,
    p_short_name text,
    p_title text,
    p_pack_type text,
    p_now bigint
) RETURNS TABLE(ok boolean, is_paid boolean, reservation_id text, credits int, conflict boolean)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_credits int := 0;
    v_res_id uuid;
BEGIN
    SELECT coalesce(u.credits, 0) INTO v_credits
    FROM public.stixy_users u
    WHERE u.user_id = p_user_id;

    IF EXISTS (
        SELECT 1 FROM public.stixy_user_packs p
        WHERE p.user_id = p_user_id AND lower(p.short_name) = lower(p_short_name)
    ) THEN
        RETURN QUERY SELECT true, true, NULL::text, coalesce(v_credits, 0), false;
        RETURN;
    END IF;

    UPDATE public.stixy_users
    SET credits = credits - 1,
        updated_at = p_now
    WHERE user_id = p_user_id AND credits > 0
    RETURNING public.stixy_users.credits INTO v_credits;

    IF NOT FOUND THEN
        RETURN QUERY SELECT false, false, NULL::text, 0, false;
        RETURN;
    END IF;

    v_res_id := gen_random_uuid();
    INSERT INTO public.stixy_pack_reservations (id, user_id, short_name, title, pack_type, status, created_at, updated_at)
    VALUES (v_res_id, p_user_id, p_short_name, left(coalesce(p_title, ''), 64), p_pack_type, 'reserved', p_now, p_now);

    RETURN QUERY SELECT true, false, v_res_id::text, v_credits, false;
EXCEPTION
    WHEN unique_violation THEN
        RAISE EXCEPTION 'RESERVATION_CONFLICT';
END;
$$;

CREATE OR REPLACE FUNCTION public.stixy_commit_pack_reservation(
    p_reservation_id uuid,
    p_user_id bigint,
    p_short_name text,
    p_title text,
    p_pack_type text,
    p_now bigint
) RETURNS int
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_credits int := 0;
BEGIN
    UPDATE public.stixy_pack_reservations
    SET status = 'committed',
        updated_at = p_now
    WHERE id = p_reservation_id
      AND user_id = p_user_id
      AND status IN ('reserved', 'committed');

    INSERT INTO public.stixy_user_packs (user_id, short_name, title, pack_type, created_at)
    VALUES (p_user_id, p_short_name, left(coalesce(p_title, ''), 64), p_pack_type, p_now)
    ON CONFLICT (user_id, short_name) DO UPDATE
        SET title = EXCLUDED.title,
            pack_type = EXCLUDED.pack_type;

    SELECT coalesce(u.credits, 0) INTO v_credits
    FROM public.stixy_users u
    WHERE u.user_id = p_user_id;

    RETURN coalesce(v_credits, 0);
END;
$$;

CREATE OR REPLACE FUNCTION public.stixy_refund_pack_reservation(
    p_reservation_id uuid,
    p_user_id bigint,
    p_now bigint
) RETURNS TABLE(refunded boolean, credits int)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_id uuid;
    v_credits int := 0;
BEGIN
    UPDATE public.stixy_pack_reservations
    SET status = 'refunded',
        updated_at = p_now
    WHERE id = p_reservation_id
      AND user_id = p_user_id
      AND status = 'reserved'
    RETURNING id INTO v_id;

    IF v_id IS NOT NULL THEN
        INSERT INTO public.stixy_users (user_id, credits, updated_at)
        VALUES (p_user_id, 1, p_now)
        ON CONFLICT (user_id) DO UPDATE
            SET credits = public.stixy_users.credits + 1,
                updated_at = EXCLUDED.updated_at
        RETURNING public.stixy_users.credits INTO v_credits;
        RETURN QUERY SELECT true, v_credits;
        RETURN;
    END IF;

    SELECT coalesce(u.credits, 0) INTO v_credits
    FROM public.stixy_users u
    WHERE u.user_id = p_user_id;
    RETURN QUERY SELECT false, coalesce(v_credits, 0);
END;
$$;

CREATE OR REPLACE FUNCTION public.stixy_list_stale_reservations(
    p_cutoff bigint,
    p_limit int DEFAULT 50
) RETURNS TABLE(id text, user_id bigint, short_name text, title text, pack_type text, created_at bigint)
LANGUAGE sql
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT r.id::text, r.user_id, r.short_name, r.title, r.pack_type, r.created_at
    FROM public.stixy_pack_reservations r
    WHERE r.status = 'reserved'
      AND r.created_at <= p_cutoff
    ORDER BY r.created_at ASC
    LIMIT GREATEST(1, LEAST(p_limit, 200));
$$;
