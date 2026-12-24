BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
-- До установки 08 закрыто. Проверка внешней подписи принадлежит доверенному координатору.
CREATE FUNCTION readable(s ident,a ident DEFAULT NULL) RETURNS boolean LANGUAGE sql STABLE AS 'SELECT false';
CREATE FUNCTION check_grant(j ident,e bigint,a ident,op text,token jsonb) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 IF EXISTS(SELECT FROM (SELECT snap FROM job WHERE job=j UNION SELECT snap FROM input WHERE job=j) i
    JOIN snapshot s USING(snap) JOIN external_version v USING(rev)) THEN
   PERFORM demand(token->>'attempt'=a AND token->>'action'=op AND (token->>'epoch')::bigint=e
    AND token->>'watermark'=(SELECT watermark FROM gate) AND token->>'signature'<>'' AND token->>'proof' ~ '^[0-9a-f]{64}$' AND
    token->>'bundle'=(SELECT encode(bundle,'hex') FROM attempt WHERE id=a AND job=j)
    AND (token->>'expires_at')::timestamptz>clock_timestamp()
    AND (token->>'expires_at')::timestamptz<=clock_timestamp()+interval '5 seconds','host grant');
 END IF;
END $$;
CREATE FUNCTION eligible(j ident,e bigint) RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT EXISTS(SELECT FROM job q JOIN run u ON u.run=q.run JOIN snapshot s ON s.snap=q.snap
  JOIN handler h ON h.spec=u.profile WHERE q.job=j AND q.epoch=e AND u.epoch=e AND u.state='active'
  AND h.status='enabled' AND s.state='sealed' AND path_ok(s.rev))
 AND EXISTS(SELECT FROM input WHERE job=j AND role='target')
 AND NOT EXISTS(SELECT FROM input i JOIN snapshot s USING(snap) WHERE i.job=j AND
  (s.state<>'sealed' OR NOT path_ok(s.rev) OR NOT readable(i.snap,i.ref)))
$$;
-- Предварительный резерв. Все ключи повторов приходят из проверенного плана, не из текста документа.
CREATE FUNCTION reserve(e bigint,j ident,w ident,f bigint,a ident,ch digest,con ident,k ident,
 pack digest,m ident,account ident,cap units,until_ts timestamptz) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM lease(j,w,f,e);
 PERFORM demand(eligible(j,e) AND NOT EXISTS(SELECT FROM attempt WHERE job=j AND transport<>'not_sent')
   AND EXISTS(SELECT FROM handler WHERE spec=ch AND kind='executor' AND status='enabled')
   AND until_ts>clock_timestamp() AND cap>0,'not eligible');
 UPDATE wallet SET remaining=remaining-cap WHERE wallet=account AND remaining>=cap;
 PERFORM demand(FOUND,'budget');
 INSERT INTO attempt(id,job,seq,channel,connection,send_key,bundle,epoch,fence,wallet,held,funding,
                     transport,validation,requested_model,recovery_until)
 VALUES(a,j,(SELECT count(*)+1 FROM attempt WHERE job=j),ch,con,k,pack,e,f,account,cap,'held',
        'reserved','pending',m,until_ts);
 INSERT INTO ledger VALUES(uuidv7()::text,a,'hold',-cap,pack);
END $$;
-- COMMIT arm допускает подготовку шага. До отправки нужны новый step_record, внешний журнал и барьер.
CREATE FUNCTION arm(e bigint,j ident,w ident,f bigint,a ident,host_grant_token jsonb DEFAULT NULL) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM lease(j,w,f,e);
 PERFORM demand(eligible(j,e),'revoked');
 PERFORM check_grant(j,e,a,'arm',host_grant_token);
 UPDATE attempt SET transport='armed',grant_sha=decode(host_grant_token->>'proof','hex') WHERE id=a AND job=j AND epoch=e AND fence=f AND transport='reserved'
 AND EXISTS(SELECT FROM handler WHERE spec=channel AND status='enabled');
 PERFORM demand(FOUND,'send already armed');
 UPDATE job SET state='reconcile',worker=NULL,expires=NULL WHERE job=j;
END $$;
-- REC принимает только минимальную квитанцию даже после отзыва. Ответ не помещается в facts.
CREATE FUNCTION observe(a ident,p digest,stage text,meta jsonb,ticket ident DEFAULT NULL,
 request_digest digest DEFAULT NULL,model ident DEFAULT NULL,result digest DEFAULT NULL) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x attempt;
BEGIN
 SELECT * INTO STRICT x FROM attempt WHERE id=a FOR UPDATE;
 IF EXISTS(SELECT FROM observation WHERE attempt=a AND proof=p) THEN
  PERFORM demand(EXISTS(SELECT FROM observation WHERE attempt=a AND proof=p AND kind=stage AND facts=meta),'receipt conflict');
  RETURN;
 END IF;
 PERFORM demand(x.transport IN ('armed','unknown','accepted') AND stage IN ('accepted','unknown','received')
  AND (stage<>'received' OR result IS NOT NULL)
  AND (ticket IS NULL OR x.remote_id IS NULL OR x.remote_id=ticket)
  AND (request_digest IS NULL OR x.request_hash IS NULL OR x.request_hash=request_digest),'receipt mismatch');
 INSERT INTO observation(attempt,proof,kind,facts) VALUES(a,p,stage,meta);
 UPDATE attempt SET transport=stage,remote_id=coalesce(ticket,remote_id),request_hash=coalesce(request_digest,request_hash),
  reported_model=coalesce(model,reported_model),receipt_sha=CASE WHEN stage='received' THEN p END,response_sha=result,
  funding=CASE WHEN stage='unknown' AND funding='held' THEN 'frozen' ELSE funding END WHERE id=a;
END $$;
-- Только заведомо не вооружённый резерв можно вернуть этой функцией.
CREATE FUNCTION close_bill(a ident,p digest,amount units) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x attempt; diff numeric;
BEGIN
 SELECT * INTO STRICT x FROM attempt WHERE id=a FOR UPDATE;
 IF x.funding IN ('settled','released') THEN
  PERFORM demand(x.bill_proof=p AND x.settled IS NOT DISTINCT FROM amount,'billing conflict'); RETURN;
 END IF;
 PERFORM demand((x.transport='reserved')=(amount IS NULL),'no proof of non-send');
 diff:=x.held-coalesce(amount,0);
 UPDATE wallet SET remaining=remaining+diff WHERE wallet=x.wallet;
 UPDATE attempt SET settled=amount,bill_proof=p,funding=CASE WHEN amount IS NULL THEN 'released' ELSE 'settled' END,
 transport=CASE WHEN amount IS NULL THEN 'not_sent' ELSE transport END WHERE id=a;
 INSERT INTO ledger VALUES(uuidv7()::text,a,CASE WHEN amount IS NULL THEN 'release' ELSE 'settle' END,diff,p);
END $$;
-- Публикация одного ответа. Результаты и evidence вставляются ТОЛЬКО в этой же транзакции.
CREATE FUNCTION decide(e bigint,j ident,a ident,v text,output ident,proof_id digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x job; y attempt; r ident;
BEGIN
 IF v IN ('accepted','incomplete') THEN PERFORM guard(e); END IF;
 SELECT * INTO STRICT x FROM job WHERE job=j FOR UPDATE;
 SELECT * INTO STRICT y FROM attempt WHERE id=a AND job=j FOR UPDATE;
 PERFORM demand(y.transport='received' AND y.validation='pending' AND
  v IN ('denied','invalid','accepted','incomplete'),'bad status');
 IF v IN ('accepted','incomplete') THEN
  PERFORM demand(eligible(j,e) AND y.epoch=e AND x.fence=y.fence AND x.state='reconcile'
   AND y.reported_model=y.requested_model AND output IS NOT NULL AND y.response_sha IS NOT NULL AND
   NOT EXISTS(SELECT FROM input i LEFT JOIN outcome o ON (i.job,i.item)=(o.job,o.item)
      WHERE i.job=j AND i.role='target' AND (o.attempt IS DISTINCT FROM a OR (v='accepted' AND o.state IN ('gap','disputed'))))
   AND NOT EXISTS(SELECT FROM outcome o WHERE o.job=j AND o.state='candidate' AND
     NOT EXISTS(SELECT FROM candidate c WHERE (c.job,c.item)=(o.job,o.item)))
   AND NOT EXISTS(SELECT FROM candidate c JOIN outcome o USING(job,item) WHERE c.job=j AND
     (o.state NOT IN ('candidate','disputed') OR NOT EXISTS
       (SELECT FROM evidence z WHERE z.id=c.id AND z.item=c.item))),'not publishable');
  SELECT rev INTO r FROM snapshot WHERE snap=x.snap;
  INSERT INTO event(eid,rev,snap,run,kind,epoch,proof) VALUES(uuidv7()::text,r,x.snap,x.run,'run.updated',e,proof_id);
 ELSE
  PERFORM demand(output IS NULL AND NOT EXISTS(SELECT FROM outcome WHERE job=j),'denied content');
 END IF;
 UPDATE attempt SET validation=v,transport='terminal',output_ref=output WHERE id=a;
 UPDATE job SET state=CASE WHEN v='denied' OR state='cancelled' THEN 'cancelled'
                           WHEN v='invalid' THEN 'failed' ELSE 'done' END WHERE job=j;
END $$;
CREATE FUNCTION start_scan(e bigint,id ident,who ident,q digest,question ident,criteria jsonb,allowed ident[])
 RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e);
 INSERT INTO scan SELECT id,who,q,e,catalog_epoch,question,criteria,'building' FROM gate;
 -- allowed перечисляет все разрешённые редакции, в т.ч. без байтов. Внешний шлюз уточняет права части.
 INSERT INTO scan_item(scan,pos,rev,snap,part,state,reason)
 SELECT id,row_number() OVER(ORDER BY r.rev,t.ordinal NULLS FIRST),r.rev,h.snap,t.part,
   CASE WHEN h.snap IS NULL THEN 'missing' WHEN NOT readable(h.snap) OR NOT path_ok(r.rev) THEN 'denied' ELSE 'pending' END,
   CASE WHEN h.snap IS NULL THEN 'no_snapshot' WHEN NOT readable(h.snap) OR NOT path_ok(r.rev) THEN 'disputed_or_closed' END
 FROM revision r LEFT JOIN head h USING(rev)
 CROSS JOIN LATERAL (SELECT NULL::ident AS part,NULL::bigint AS ordinal UNION ALL
   SELECT p.part,p.ordinal FROM part p WHERE p.snap=h.snap) t
 WHERE r.rev=ANY(allowed) AND NOT r.revoked AND EXISTS(SELECT FROM document d WHERE d.doc=r.doc AND NOT revoked);
 PERFORM demand((SELECT count(*) FROM scan_item WHERE scan=id AND part IS NULL)=cardinality(allowed),'scope mismatch');
 UPDATE scan SET state='active' WHERE scan=id;
END $$;
CREATE FUNCTION accept_item(e bigint,id ident,who ident,i bigint,h digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e);
 UPDATE scan_item t SET state='read',proof=h FROM scan s WHERE s.scan=id AND t.scan=id AND t.pos=i AND s.actor=who AND s.epoch=e
  AND s.state='active' AND path_ok(t.rev) AND readable(t.snap) AND (t.state='pending' OR (t.state='read' AND t.proof=h));
 PERFORM demand(FOUND,'scan conflict');
END $$;
CREATE FUNCTION step_record(e bigint,a ident,p digest,op ident,meta jsonb,host_grant_token jsonb DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE x job; y attempt;
BEGIN
 PERFORM guard(e);
 SELECT q.* INTO STRICT x FROM job q JOIN attempt t USING(job) WHERE t.id=a FOR UPDATE OF q;
 SELECT * INTO STRICT y FROM attempt WHERE id=a FOR UPDATE;
 PERFORM demand(op IN ('upload.armed','upload.seen','call.armed','call.seen','cleanup.armed','cleanup.seen','bill.seen','reconcile')
    AND y.transport NOT IN ('reserved','not_sent'),'step');
 IF EXISTS(SELECT FROM observation WHERE attempt=a AND proof=p) THEN
   PERFORM demand(EXISTS(SELECT FROM observation WHERE attempt=a AND proof=p AND kind=op AND facts=meta),'step conflict');
   RETURN false;
 END IF;
 IF op IN ('upload.armed','call.armed') THEN
   PERFORM demand(y.transport='armed' AND x.state='reconcile' AND x.fence=y.fence AND y.epoch=e AND eligible(x.job,e)
    AND EXISTS(SELECT FROM handler WHERE spec=y.channel AND status='enabled')
    AND NOT EXISTS(SELECT FROM observation WHERE attempt=a AND kind='call.armed'),'stale step');
   PERFORM check_grant(x.job,e,a,op,host_grant_token);
   IF host_grant_token IS NOT NULL THEN
     PERFORM demand(meta->>'grant_sha'=host_grant_token->>'proof','grant proof');
   END IF;
 END IF;
 INSERT INTO observation(attempt,proof,kind,facts) VALUES(a,p,op,meta);
 RETURN true;
END $$;
CREATE FUNCTION adjust(e bigint,a ident,delta_units numeric,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x attempt;
BEGIN
 PERFORM guard(e);
 SELECT * INTO STRICT x FROM attempt WHERE id=a FOR UPDATE;
 PERFORM demand(x.funding='settled','unsettled');
 IF EXISTS(SELECT FROM ledger WHERE attempt=a AND kind='adjust' AND proof=p) THEN
   PERFORM demand(EXISTS(SELECT FROM ledger WHERE attempt=a AND kind='adjust' AND proof=p AND delta=delta_units),'adjust conflict');
   RETURN;
 END IF;
 PERFORM demand(x.settled>=delta_units+coalesce((SELECT sum(delta) FROM ledger WHERE attempt=a AND kind='adjust'),0),'over-refund');
 INSERT INTO ledger VALUES(uuidv7()::text,a,'adjust',delta_units,p);
 UPDATE wallet SET remaining=remaining+delta_units WHERE wallet=x.wallet;
END $$;
CREATE FUNCTION abandon_attempt(e bigint,a ident,why ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x job; y attempt;
BEGIN
 PERFORM guard(e);
 SELECT q.* INTO STRICT x FROM job q JOIN attempt t USING(job) WHERE t.id=a FOR UPDATE OF q;
 SELECT * INTO STRICT y FROM attempt WHERE id=a FOR UPDATE;
 IF y.transport='terminal' THEN
   PERFORM demand(EXISTS(SELECT FROM observation WHERE attempt=a AND kind='lost_outcome' AND proof=p AND facts->>'reason'=why),'terminal');
   RETURN;
 END IF;
 PERFORM demand(y.transport IN ('armed','unknown','accepted') AND x.state IN ('reconcile','cancelled'),'not outstanding');
 INSERT INTO observation(attempt,proof,kind,facts) VALUES(a,p,'lost_outcome',jsonb_build_object('reason',why));
 UPDATE attempt SET transport='terminal',validation=CASE WHEN x.state='cancelled' THEN 'denied' ELSE 'invalid' END,
   funding=CASE WHEN funding='held' THEN 'frozen' ELSE funding END WHERE id=a;
 UPDATE job SET state='failed',reason='lost_outcome' WHERE job=x.job AND state='reconcile';
 INSERT INTO audit(actor,action,object_id,decision,epoch,proof) VALUES('reconciler','abandon',a,why,e,p);
 INSERT INTO event(eid,rev,snap,run,kind,epoch,proof)
  SELECT uuidv7()::text,s.rev,s.snap,x.run,'run.updated',e,p FROM snapshot s WHERE s.snap=x.snap;
END $$;
CREATE OR REPLACE FUNCTION scan_next(e bigint,id ident,who ident,lim int,allowed ident[])
RETURNS SETOF scan_item LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e);
 PERFORM demand(lim BETWEEN 1 AND 1000 AND EXISTS(SELECT FROM scan WHERE scan=id AND actor=who AND epoch=e AND state='active'),'scan stale');
 PERFORM demand(NOT EXISTS(SELECT FROM scan_item t WHERE t.scan=id AND t.state='pending' AND
  (coalesce(t.rev=ANY(allowed),false) IS FALSE OR NOT path_ok(t.rev) OR NOT readable(t.snap))),'scan paused');
 RETURN QUERY SELECT t.* FROM scan_item t WHERE t.scan=id AND t.state='pending' ORDER BY pos LIMIT lim;
END $$;
COMMIT;
