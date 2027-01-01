-- Give a database to the login of its app: all of it, and no other database (tasks/db/ensure_app_logins.yaml).
-- Runs in that database as the superuser, in one transaction, with the psql variables login, database, password and
-- parameters (server settings that only a superuser may change and this app changes too; comma separated, mostly empty).
-- Running it again changes nothing. An app that is signed in goes on working, also one that still uses the superuser.
SET lock_timeout = '15s';

SELECT format('CREATE ROLE %I', :'login') WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'login') \gexec
ALTER ROLE :"login" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'password';
ALTER DATABASE :"database" OWNER TO :"login";
-- Every login may connect to every database until this is taken away
REVOKE ALL ON DATABASE :"database" FROM PUBLIC;
SELECT format('GRANT SET ON PARAMETER %I TO %I', name, :'login') FROM unnest(string_to_array(:'parameters', ',')) AS name \gexec

-- Everything in it that has another owner. What belongs to an extension stays with the superuser, and a sequence of a
-- column follows its table. The schema public belongs to the owner of the database by itself.
CREATE TEMPORARY TABLE to_hand_over ON COMMIT DROP AS
WITH login AS (SELECT oid FROM pg_roles WHERE rolname = :'login'),
     ours AS (SELECT oid FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'),
     kept AS (SELECT classid, objid FROM pg_depend WHERE deptype = 'e'
              UNION SELECT classid, objid FROM pg_depend
              WHERE classid = 'pg_class'::regclass AND refclassid = 'pg_class'::regclass AND deptype IN ('a', 'i')
                AND objid IN (SELECT oid FROM pg_class WHERE relkind = 'S'))
SELECT format('ALTER SCHEMA %I OWNER TO %I', nspname, :'login') AS statement
  FROM pg_namespace n
  WHERE n.oid IN (SELECT oid FROM ours) AND nspname <> 'public' AND nspowner <> (SELECT oid FROM login)
    AND ('pg_namespace'::regclass, n.oid) NOT IN (SELECT classid, objid FROM kept)
UNION ALL
SELECT format('ALTER %s %s OWNER TO %I',
              CASE relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                           WHEN 'f' THEN 'FOREIGN TABLE' WHEN 'c' THEN 'TYPE' ELSE 'TABLE' END,
              c.oid::regclass, :'login')
  FROM pg_class c
  WHERE relnamespace IN (SELECT oid FROM ours) AND relkind IN ('r', 'p', 'v', 'm', 'f', 'S', 'c')
    AND relowner <> (SELECT oid FROM login) AND ('pg_class'::regclass, c.oid) NOT IN (SELECT classid, objid FROM kept)
    AND NOT (relkind = 'c' AND ('pg_type'::regclass, c.reltype) IN (SELECT classid, objid FROM kept))
UNION ALL
SELECT format('ALTER ROUTINE %s OWNER TO %I', p.oid::regprocedure, :'login')
  FROM pg_proc p
  WHERE pronamespace IN (SELECT oid FROM ours) AND proowner <> (SELECT oid FROM login)
    AND ('pg_proc'::regclass, p.oid) NOT IN (SELECT classid, objid FROM kept)
UNION ALL
SELECT format('ALTER TYPE %s OWNER TO %I', format_type(t.oid, NULL), :'login')
  FROM pg_type t
  WHERE typnamespace IN (SELECT oid FROM ours) AND typtype IN ('e', 'd', 'r') AND typowner <> (SELECT oid FROM login)
    AND ('pg_type'::regclass, t.oid) NOT IN (SELECT classid, objid FROM kept);

SELECT 'handed over: ' || count(*) FROM to_hand_over;
SELECT statement FROM to_hand_over \gexec
