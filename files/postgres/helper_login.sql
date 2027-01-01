-- A login for scripts that drop, create and fill the database of an app (tasks/db/ensure_app_logins.yaml).
-- Runs as the superuser, in one transaction, with the psql variables login, password, owner (the login of that app) and
-- parameters (as in app_login.sql). As a member of the owner it may do with that database what the owner may; it may create
-- databases, and it sees no other one unless an app names it in db_readers. Running it again changes nothing.
SET lock_timeout = '15s';

SELECT format('CREATE ROLE %I', :'login') WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'login') \gexec
ALTER ROLE :"login" LOGIN CREATEDB NOSUPERUSER NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'password';
GRANT :"owner" TO :"login";
SELECT format('GRANT SET ON PARAMETER %I TO %I', name, :'login') FROM unnest(string_to_array(:'parameters', ',')) AS name \gexec
SELECT 'helper of ' || :'owner' || ', handed over: 0';
