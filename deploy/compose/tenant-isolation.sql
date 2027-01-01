-- Run as the database owner after migrating the schema and before enabling MSP.
-- The application owner and worker account must be trusted. No login for the scoped role.
BEGIN;
DO $$
DECLARE tab record;
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ocm_scoped') THEN
    CREATE ROLE ocm_scoped NOLOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT;
  ELSIF EXISTS (SELECT FROM pg_roles WHERE rolname='ocm_scoped' AND (rolcanlogin OR rolsuper OR rolbypassrls)) THEN
    RAISE EXCEPTION 'unsafe scoped role';
  END IF;
  EXECUTE format('GRANT ocm_scoped TO %I', current_user);
  FOR tab IN SELECT c.table_name, c.column_name FROM information_schema.columns c
      WHERE c.table_schema='public' AND (c.column_name='tenant_id'
      OR (c.table_name='tenants' AND c.column_name='id'))
      AND c.table_name IN (SELECT tablename FROM pg_tables WHERE schemaname='public')
  LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY',tab.table_name);
    EXECUTE format('DROP POLICY IF EXISTS ocm_scope ON public.%I',tab.table_name);
    EXECUTE format('CREATE POLICY ocm_scope ON public.%I TO ocm_scoped USING (%I = NULLIF(current_setting(''ocm.tenant'',true),'''')::uuid) WITH CHECK (%I = NULLIF(current_setting(''ocm.tenant'',true),'''')::uuid)',tab.table_name,tab.column_name,tab.column_name);
    EXECUTE format('GRANT SELECT,INSERT,UPDATE,DELETE ON public.%I TO ocm_scoped',tab.table_name);
  END LOOP;
END $$;
GRANT USAGE ON SCHEMA public TO ocm_scoped;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO ocm_scoped;
GRANT SELECT ON public.plugins TO ocm_scoped;
REVOKE UPDATE, DELETE ON public.audit_log FROM ocm_scoped;
COMMIT;
