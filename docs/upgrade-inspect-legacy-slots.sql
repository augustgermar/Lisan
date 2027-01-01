-- Legacy recurring slots that may follow an unknown-effect failure. READ ONLY.
-- Run against a COPY (sqlite3 <DB> ".backup copy.sqlite") with all workers stopped.
-- Lists every queued or retry_wait recurring slot of an unsafe job type and how the
-- most recent earlier occurrence of the same series (same type, rule and payload
-- apart from "due") ended.
SELECT j.id AS slot, j.job_type, j.status, j.scheduled_for, j.recurrence,
       (SELECT p.id || ' | ' || p.status || ' | ' || COALESCE(substr(p.error,1,80),'')
          FROM jobs p
         WHERE p.id <> j.id AND p.job_type = j.job_type AND p.recurrence = j.recurrence
           AND json_remove(p.payload_json,'$.due') = json_remove(j.payload_json,'$.due')
           AND p.created_at <= j.created_at
         ORDER BY p.created_at DESC LIMIT 1) AS prior_occurrence
  FROM jobs j
 WHERE j.status IN ('queued','retry_wait') AND j.recurrence IS NOT NULL
   AND j.job_type IN ('task.reminder','agent.delegate','task.run_codex','task.prompt','plan.run','adjutant.cycle',
                     'self_repair.propose','self_repair.apply','self_repair.restart');
