SET search_path=fs,pg_catalog,pg_temp;
GRANT USAGE ON SCHEMA fs TO fs_binding;
GRANT SELECT ON lib_gate,lib_blob,lib_replica,lib_document,lib_revision,lib_acquisition,host_refs,hst_external_document,hst_external_version,wrk_subscriber TO fs_binding;
GRANT INSERT ON lib_blob,lib_replica,lib_document,lib_revision,lib_acquisition,hst_external_document,hst_external_version,wrk_event,wrk_delivery TO fs_binding;
GRANT UPDATE(catalog_epoch) ON lib_gate TO fs_binding;
GRANT EXECUTE ON FUNCTION demand,guard,path_ok,receive TO fs_binding;
ALTER FUNCTION receive_bound OWNER TO fs_binding;
ALTER FUNCTION host_status OWNER TO fs_binding;
