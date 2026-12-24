"""Small frozen experiment matrix, no documents, no models, disposable PG19."""
import sys
from pathlib import Path
sys.dont_write_bytecode=True
lab=Path(__file__).resolve().parent
sys.path.insert(0,str(lab.parent/'p03'))
from db import cluster, reject, check, SQL

def run():
    with cluster() as (a,_,__,___):
        q=a.query
        for path in sorted(SQL.glob('0[1-2]*sql')):q(path.read_text())
        q((SQL.parent/'p031/09-benchmark.sql').read_text())
        q("""CREATE FUNCTION bench.h(text) RETURNS bytea LANGUAGE sql AS $$SELECT sha256(convert_to($1,'UTF8'))$$;
        GRANT EXECUTE ON FUNCTION bench.h(text) TO fs_evaluator; SET ROLE fs_evaluator; SET search_path=bench,pg_catalog;""")
        study="""INSERT INTO study VALUES(h('A'),ARRAY(SELECT h(n::text) FROM generate_series(1,50)n),
                    ARRAY[h('a'),h('b')],1,h('protocol'),'test')"""
        q(reject(study.replace("h('b')","h('a')"),'check constraint'))
        q(study+';')
        q(reject("UPDATE study SET reps=2",'permission denied'))
        check(q('SELECT count(*) FROM matrix WHERE status=\'pending\';'),['100'])
        entry="INSERT INTO result VALUES(h('A'),h('1'),h('a'),1,'timeout',NULL,h('trace'))"
        q(reject(entry.replace("h('1')","h('51')"),'unexpected trial'))
        q(reject(entry.replace("1,'timeout'","2,'timeout'"),'unexpected trial'))
        q(reject(entry.replace("timeout","ok"),'check constraint'))
        q("BEGIN;"+entry+";ROLLBACK;")
        check(q('SELECT count(*) FROM result;'),['0'])
        q(entry+';')
        q(reject(entry,'duplicate key'))
        q("INSERT INTO result SELECT study,source,route,rep,'unsupported',NULL,h(source::text||route::text) FROM matrix WHERE status='pending';")
        check(q("SELECT status,count(*) FROM matrix GROUP BY status ORDER BY status;"),['timeout|1','unsupported|99'])
        q("""INSERT INTO score SELECT study,source,route,rep,h('v1'),h(source::text),'loss',h('d1') FROM result;
            INSERT INTO score SELECT study,source,route,rep,h('v2'),h(source::text),'loss',h('d2') FROM result;""")
        check(q("""SELECT count(*),count(s.verdict),count(m.identity) FROM matrix m
            LEFT JOIN score s ON (m.study,m.source,m.route,m.rep)=(s.study,s.source,s.route,s.rep)
            AND s.scoring=h('v2');"""),['100|100|0'])
        print('PG19 bench: 50 synthetic IDs x 2 mock routes, duplicate, mutation, extra slot, missing output rejected')
        print('OK rollback, 1 timeout, 99 unsupported, 100 trials retained, 2 score versions, 0 verified identities')
if __name__=='__main__': run()
