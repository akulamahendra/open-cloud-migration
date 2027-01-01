-- Install only on an approved source database. The counter serializes captured
-- transactions so event IDs follow commit order and aborted writes leave no gaps.
-- Attach one AFTER trigger per selected table as demonstrated below.
BEGIN;
CREATE TABLE IF NOT EXISTS public.ocm_counter (
    singleton boolean PRIMARY KEY CHECK (singleton),
    last_id bigint NOT NULL
);
INSERT INTO public.ocm_counter VALUES (true,0) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS public.ocm_changes (
    event_id bigint PRIMARY KEY,
    table_name text NOT NULL,
    key_json text NOT NULL
);
CREATE OR REPLACE FUNCTION public.ocm_capture() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    old_key jsonb;
    new_key jsonb;
    next_id bigint;
BEGIN
    IF TG_TABLE_SCHEMA <> 'public' OR TG_NARGS=0 OR TG_TABLE_NAME IN ('ocm_changes','ocm_counter') THEN
        RAISE EXCEPTION 'invalid capture target';
    END IF;
    IF TG_OP <> 'INSERT' THEN
        SELECT jsonb_object_agg(k, to_jsonb(OLD)->k) INTO old_key FROM unnest(TG_ARGV) k;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        SELECT jsonb_object_agg(k, to_jsonb(NEW)->k) INTO new_key FROM unnest(TG_ARGV) k;
    END IF;
    IF EXISTS (SELECT FROM jsonb_each(coalesce(new_key,old_key)) WHERE value='null'::jsonb) THEN
        RAISE EXCEPTION 'invalid capture key';
    END IF;
    IF old_key IS NOT NULL AND old_key IS DISTINCT FROM new_key THEN
        UPDATE public.ocm_counter SET last_id=last_id+1 RETURNING last_id INTO next_id;
        INSERT INTO public.ocm_changes VALUES (next_id,TG_TABLE_NAME,old_key::text);
    END IF;
    IF new_key IS NOT NULL THEN
        UPDATE public.ocm_counter SET last_id=last_id+1 RETURNING last_id INTO next_id;
        INSERT INTO public.ocm_changes VALUES (next_id,TG_TABLE_NAME,new_key::text);
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION public.ocm_capture() FROM PUBLIC;
COMMIT;
-- Example for a table with primary key id, installed by the function owner:
-- CREATE TRIGGER ocm_capture AFTER INSERT OR UPDATE OR DELETE ON public.orders
-- FOR EACH ROW EXECUTE FUNCTION public.ocm_capture('id');
