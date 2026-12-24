INSERT INTO snapshot(snap,rev,reader,build_key,state,inventory)
VALUES('large','direct',h('r'),h('large'),'building','unknown');
INSERT INTO part(snap,part,ordinal,locator,acl,state)
SELECT 'large','p'||i,i-1,'{}','visible','pending' FROM generate_series(1,1200) i;
INSERT INTO block
SELECT 'large',part,0,'json1',octet_length(body),sha256(body),sha256(body),body,'{}',h('xml')
FROM (SELECT part,convert_to('{"text":"sample '||part||'"}','UTF8') body FROM part WHERE snap='large') raw;
INSERT INTO anchor SELECT snap,part,part,0,'{}' FROM part WHERE snap='large';
UPDATE part SET state='stored',proof=h('read'),blocks=1 WHERE snap='large';
DO $$ BEGIN
 BEGIN
   PERFORM seal(1,'large',h('all'),h('inventory'),1200);
   RAISE EXCEPTION 'missing event undetected';
 EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'unwitnessed block' THEN RAISE; END IF; END;
END $$;
INSERT INTO event(eid,rev,snap,part,n,kind,epoch,proof)
 SELECT uuidv7()::text,'direct',snap,part,n,'block.stored',1,raw_sha FROM block WHERE snap='large';
SELECT seal(1,'large',h('all'),h('inventory'),1200);
SELECT promote(1,'direct','large',NULL);
SELECT promote(1,'direct','large',NULL);
SELECT demand((SELECT count(*)=1 FROM event WHERE rev='direct' AND kind='head.promoted'),'duplicate promotion');
INSERT INTO generation(recipe,cut,state) SELECT h('v1'),catalog_epoch,'building' FROM gate;
INSERT INTO search_entry SELECT 1,snap,part,0,convert_from(body,'UTF8')::jsonb->>'text','{}'
FROM block WHERE snap='large';
SELECT switch_index(1,1,h('index'));
SELECT demand((SELECT count(*)=1200 FROM search_entry WHERE to_tsvector('simple',body)
 @@ plainto_tsquery('simple','sample')),'index');
SELECT demand((SELECT count(*)=1 FROM search_entry WHERE strpos(body,'p1200')>0),'tail');
INSERT INTO document VALUES('missing');
INSERT INTO revision(rev,doc,version_no,depth,acl,availability,reason,retain_to)
VALUES('missing','missing',1,0,'demo','missing','unavailable','infinity');
SELECT start_scan(1,'scan','reader',h('query'),'q','{}',ARRAY['direct','missing']::ident[]);
SELECT demand((SELECT count(*)=1202 AND count(*) FILTER(WHERE state='missing')=1 FROM scan_item),'scope');
SELECT accept_item(1,'scan','reader',pos,h(part)) FROM scan_item WHERE scan='scan' AND part IS NOT NULL AND pos<=601;
INSERT INTO revision(rev,doc,version_no,depth,acl,availability,reason,retain_to)
VALUES('new','direct',2,0,'demo','missing','unavailable','infinity');
SELECT accept_item(1,'scan','reader',pos,h(part)) FROM scan_item WHERE scan='scan' AND part IS NOT NULL AND state='pending';
SELECT accept_item(1,'scan','reader',1201,h('p1200'));
SELECT demand((SELECT count(*)=1200 AND count(DISTINCT proof)=1200 AND bool_or(part='p1200') FROM scan_item
 WHERE state='read' AND rev='direct'),'missing last');
SELECT accept_item(1,'scan','reader',1,h('summary'));
EXECUTE scan_close('scan');
SELECT demand((SELECT state='closed' FROM scan WHERE scan='scan'),'close scan');
SELECT subscribe('late');
SELECT demand((SELECT count(*) FROM delivery WHERE consumer='late')=(SELECT count(*) FROM event),'late');
SELECT open_run(1,'q','s','actor',h('p'),'r1',h('question'),'{}');
SELECT demand(open_run(1,'q2','s','actor',h('p'),'r2',h('question'),'{}')='q','duplicate run');
INSERT INTO job(job,snap,part,run,stage,work_sha,epoch,state)
VALUES('agent','s','sheet1','q','analyze',h('task'),1,'ready');
INSERT INTO input SELECT 'agent',c,'s','row3',jsonb_build_object('cell',c),
 CASE WHEN c='D3' THEN 'context' ELSE 'target' END,h(c) FROM unnest(ARRAY['E3','F3','D3']) c;
DO $$ BEGIN
 BEGIN
   INSERT INTO job(job,snap,part,run,stage,work_sha,epoch,state)
    VALUES('repacked','s','sheet1','q','analyze',h('other window'),1,'ready');
   INSERT INTO input VALUES('repacked','x','s','row3','{"cell":"F3"}','target',h('new'));
   PERFORM activate(1,'q',h('bad plan'));
   RAISE EXCEPTION 'target accepted twice';
 EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'duplicate target' THEN RAISE; END IF; END;
END $$;
SELECT activate(1,'q',h('plan'));
INSERT INTO wallet VALUES('cash','USD-8',100,100);
