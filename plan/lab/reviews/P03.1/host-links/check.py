"""One isolated PG19 test, synthetic IDs only. No documents, no host DB."""
import sys
from pathlib import Path
sys.dont_write_bytecode=True
lab=Path(__file__).resolve().parent
sys.path.insert(0,str(lab.parents[2]/'p03'))
from db import cluster, reject, check, SQL

def main():
    with cluster() as (a,_,__,___):
        q=a.query
        print(q('SHOW server_version;')[0])
        for glob in ('0[1-4]*sql','06*sql'):
            for path in sorted(SQL.glob(glob)):q(path.read_text())
        q((SQL.parent/'p031/08-policy.sql').read_text())
        q((lab/'binding.sql').read_text())
        q("""SET search_path=fs,pg_catalog;
        CREATE FUNCTION h(text) RETURNS bytea LANGUAGE sql AS $$SELECT sha256(convert_to($1,'UTF8'))$$;
        -- Test wrapper for a single transaction. Input hashes are synthetic.
        CREATE FUNCTION demo(src text,ty text,occ text,ver text,d text,n bigint,r text,k text,content text)
        RETURNS text LANGUAGE plpgsql AS $$
        DECLARE p jsonb; accepted text;
        BEGIN
         p:=jsonb_build_object('ref',jsonb_build_array(ty,'42',occ,ver));
         accepted:=receive(1,src,k,h(jsonb_build_array(src,p,d,n,content)::text),r,d,n,
              NULL,NULL,'acl',h(content),123,'vol',content,'v1','infinity',p);
         RETURN bind_received(1,src,k,accepted,ty,'42',occ,ver);
        END $$;
        GRANT EXECUTE ON FUNCTION h,demo TO fs_coordinator;
        INSERT INTO gate(space,epoch,ready,watermark) VALUES(uuidv7(),1,true,'w');
        SET ROLE fs_coordinator;""")
        call="demo('install-1','file','slot-A','99','d1',1,'r1','k1','bytes')"
        q("BEGIN; SELECT "+call+"; ROLLBACK;")
        check(q("SELECT count(*) FROM revision; SELECT count(*) FROM host_refs;"),['0','0'])
        check(q('SELECT '+call+'; SELECT '+call+';'),['r1','r1'])
        check(q("SELECT count(*) FROM acquisition; SELECT count(*) FROM event;"),['1','1'])
        q(reject("PERFORM "+call.replace("'bytes'","'wrong'"),'request conflict'))
        q(reject("PERFORM bind_received(1,'install-1','k1','r1','file','42','slot-B','99')",'no matching proof'))
        q(reject("PERFORM demo('install-1','file','slot-A','99','d1',2,'bad','k2','wrong')",'external version conflict'))
        q(reject("PERFORM demo('install-1','file','slot-A','99','bad',1,'bad','k2','wrong')",'external document conflict'))
        check(q("SELECT count(*) FROM revision; SELECT count(*) FROM event; SELECT count(*) FROM acquisition;"),['1','1','1'])
        print('OK rollback, replay, altered bytes, wrong proof, conflicting document and version, no orphan events')
        q("""SELECT demo('install-1','file','slot-B','99','d2',1,'r2','k2','bytes');
             SELECT demo('install-2','file','slot-A','99','d3',1,'r3','k1','bytes');
             SELECT demo('install-1','asset','slot-A','99','d4',1,'r4','k4','bytes');
             SELECT demo('install-1','file','slot-A','100','d1',2,'r5','k5','next');""")
        check(q("SELECT count(*) FROM host_refs; SELECT count(*) FROM blob; SELECT count(*) FROM revision WHERE parent IS NOT NULL;"),['5','2','0'])
        check(q("SELECT rev FROM host_refs WHERE (source,kind,object_key,occurrence,version_key)=('install-1','file','42','slot-A','100');"),['r5'])
        check(q("SELECT source,kind,object_key,occurrence,version_key FROM host_refs WHERE rev='r2';"),['install-1|file|42|slot-B|99'])
        q("SELECT revoke_path(1,'r1','actor','w2',h('stop'));")
        check(q("SELECT rev,path_ok(rev) FROM host_refs ORDER BY rev;"),['r1|f','r2|t','r3|t','r4|t','r5|t'])
        print('OK two-way lookup, 5 revisions, 2 blobs, 0 fabricated parent revisions, selective revocation')
if __name__=='__main__':main()
