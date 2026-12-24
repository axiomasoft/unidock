DO $$ BEGIN
 IF current_setting('server_version_num')::int/10000 <> 19 OR current_setting('server_encoding') <> 'UTF8'
 THEN RAISE EXCEPTION 'PostgreSQL 19 UTF8 required'; END IF;
END $$;
CREATE ROLE fs_owner NOLOGIN;
CREATE ROLE fs_coordinator NOLOGIN;
CREATE ROLE fs_ingress NOLOGIN;
CREATE ROLE fs_standalone NOLOGIN;
CREATE ROLE fs_binding NOLOGIN;
CREATE ROLE coordinator LOGIN IN ROLE fs_coordinator;
CREATE ROLE ingress LOGIN IN ROLE fs_ingress;
CREATE ROLE consumer LOGIN;
CREATE DATABASE fs OWNER fs_owner;
CREATE DATABASE recipient OWNER fs_owner;
REVOKE ALL ON DATABASE fs,recipient FROM PUBLIC;
GRANT CONNECT ON DATABASE fs TO coordinator,ingress;
GRANT CONNECT ON DATABASE recipient TO consumer;
GRANT fs_coordinator TO fs_standalone;
