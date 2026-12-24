UPDATE job j SET state='ready',worker=NULL,expires=NULL FROM snapshot s
       WHERE j.snap=s.snap AND s.state='building' AND j.stage='read' AND j.state='leased';
