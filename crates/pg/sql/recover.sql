UPDATE wrk_job j SET state='ready',worker=NULL,expires=NULL FROM lib_snapshot s
       WHERE j.snap=s.snap AND s.state='building' AND j.stage='read' AND j.state='leased';
