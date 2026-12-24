-- Уже действует epoch=2. Прямой путь к той же книге открыт, обрабатываем независимый новый вопрос.
SELECT open_run(2,'two','large','actor',h('p'),'r3',h('another'),'{}');
INSERT INTO job(job,snap,part,run,stage,work_sha,epoch,state)
VALUES('j2','large','p1200','two','analyze',h('second'),2,'ready');
INSERT INTO input VALUES('j2','tail','large','p1200','{}','target',h('tail')),
 ('j2','prev','large','p1199','{}','context',h('prev'));
SELECT activate(2,'two',h('plan2'));
SELECT demand((SELECT job FROM claim(2,'second',60))='j2','claim');
SELECT heartbeat(2,'j2','second',1,60);
SELECT reserve(2,'j2','second',1,'a2',h('c'),'fake','k2',h('packet2'),'mock','cash',50,'infinity');
SELECT arm(2,'j2','second',1,'a2');
EXECUTE step_record('a2',h('file0'),'upload.armed','{"slot":"0"}');
EXECUTE step_record('a2',h('file1'),'upload.armed','{"slot":"1"}');
EXECUTE step_record('a2',h('sent0'),'upload.seen','{"slot":"0"}');
EXECUTE step_record('a2',h('sent1'),'upload.seen','{"slot":"1"}');
EXECUTE step_record('a2',h('before'),'call.armed','{}');
SELECT observe('a2',h('got2'),'received','{}','id2',h('remote2'),'mock',h('output2'));
DO $$ BEGIN
 BEGIN
   PERFORM decide(2,'j2','a2','accepted','out',h('wrong'));
   RAISE EXCEPTION 'missing outcome accepted';
 EXCEPTION WHEN raise_exception THEN IF SQLERRM<>'not publishable' THEN RAISE; END IF; END;
 BEGIN
   INSERT INTO outcome VALUES('j2','prev','target','a2','candidate',NULL,h('bad'));
   RAISE EXCEPTION 'context was target';
 EXCEPTION WHEN foreign_key_violation THEN NULL; END;
END $$;
BEGIN;
SELECT guard(2);
INSERT INTO outcome VALUES('j2','tail','target','a2','candidate',NULL,h('found'));
INSERT INTO candidate VALUES('c2','j2','tail','{"value":"p1200"}',h('test'),NULL);
INSERT INTO evidence VALUES('c2','j2','tail','literal',h('p1200'));
SELECT decide(2,'j2','a2','accepted','protected-2',h('done2'));
COMMIT;
SELECT close_bill('a2',h('invoice2'),37);
SELECT demand((SELECT remaining=62 FROM wallet WHERE wallet='cash'),'amount');
SELECT demand((SELECT count(*)=1 FROM event WHERE kind='run.updated'),'publish');
INSERT INTO resource_pool VALUES('scratch',30,0);
SELECT allocate('scratch','t','j2',20);
SELECT allocate('scratch','t','j2',20);
SELECT release_resource('t',h('gone'));
SELECT release_resource('t',h('gone'));
SELECT demand((SELECT allocated=0 FROM resource_pool),'quota return');
EXECUTE settle_check;
SELECT demand(NOT EXISTS(SELECT FROM wallet w LEFT JOIN attempt a ON w.wallet=a.wallet LEFT JOIN ledger l ON l.attempt=a.id
 GROUP BY w.wallet HAVING w.ceiling+coalesce(sum(l.delta),0)<>w.remaining),'ledger');
-- Неплатный локальный анализ по той же версии. Реальная проверка цитаты остаётся в ядре.
SELECT open_run(2,'local','large','actor',h('p'),'r4',h('literal'),'{}');
EXECUTE schedule('small','large','p1200','local','verify',h('small'),2);
EXECUTE plan_input('small','tail','large','p1200','{}','target',h('tail'));
SELECT activate(2,'local',h('deterministic'));
SELECT demand((SELECT job FROM claim(2,'worker',60))='small','local');
EXECUTE suspend_job('small','worker',1,2,'pause');
EXECUTE resume_job('small',2,2);
SELECT demand((SELECT fence FROM claim(2,'worker',60))=2,'resume');
BEGIN;
SELECT guard(2);
SELECT lease('small','worker',2,2);
EXECUTE mark('small','tail',NULL,'candidate',NULL,h('found'));
EXECUTE propose('c3','small','tail','{"value":"p1200"}',h('literal'),NULL);
EXECUTE cite('c3','small','tail','literal',h('p1200'));
EXECUTE finish_local('small','worker',2,2);
EXECUTE publish('e3','direct','large','local','run.updated',2,h('dom'));
COMMIT;
SELECT demand((SELECT state='done' FROM job WHERE job='small'),'local done');
EXECUTE review_value('v3','c3','second',h('independent'),h('lineage'),h('proof'),'confirmed');
EXECUTE state_run('local','active','complete',2);
SELECT demand((SELECT state='complete' FROM run WHERE run='local'),'complete');
