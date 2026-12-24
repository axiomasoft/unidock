SET search_path=fs,pg_catalog,pg_temp;
GRANT USAGE ON SCHEMA fs TO fs_binding;
GRANT SELECT ON gate,blob,replica,document,revision,acquisition,host_refs,external_document,external_version,subscriber TO fs_binding;
GRANT INSERT ON blob,replica,document,revision,acquisition,external_document,external_version,event,delivery TO fs_binding;
GRANT UPDATE(catalog_epoch) ON gate TO fs_binding;
GRANT EXECUTE ON FUNCTION demand,guard,path_ok,receive TO fs_binding;
ALTER FUNCTION receive_bound OWNER TO fs_binding;
ALTER FUNCTION host_status OWNER TO fs_binding;
