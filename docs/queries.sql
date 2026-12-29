-- Try them with: sqlite3 -box spendsweep.db < docs/queries.sql

-- 1. Waste per scan
SELECT id, started_at, status, total_microusd / 1e6 AS usd_per_month, unpriced
FROM scans WHERE finished_at IS NOT NULL ORDER BY started_at;

-- 2. Which check finds the most money, in the newest scan
SELECT rule_id, COUNT(*) AS problems, SUM(monthly_microusd) / 1e6 AS usd_per_month
FROM findings
WHERE scan_id = (SELECT id FROM scans WHERE finished_at IS NOT NULL
                 ORDER BY started_at DESC LIMIT 1)
GROUP BY rule_id ORDER BY usd_per_month DESC;

-- 3. Change since the scan before, over checks that ran in both
WITH ordered AS (
  SELECT id, started_at,
         LAG(id) OVER (PARTITION BY account_id ORDER BY started_at) AS before_id
  FROM scans WHERE finished_at IS NOT NULL
), both_ran AS (
  SELECT o.id, o.before_id, o.started_at, now.rule_id, now.region
  FROM ordered o
  JOIN checks now ON now.scan_id = o.id AND now.status = 'ok'
  JOIN checks old ON old.scan_id = o.before_id AND old.status = 'ok'
                 AND old.rule_id = now.rule_id AND old.region = now.region
), sums AS (
  SELECT b.id, b.started_at,
         (SELECT COALESCE(SUM(monthly_microusd), 0) FROM findings f WHERE f.scan_id = b.id
            AND f.rule_id = b.rule_id AND f.region = b.region) AS usd_now,
         (SELECT COALESCE(SUM(monthly_microusd), 0) FROM findings f WHERE f.scan_id = b.before_id
            AND f.rule_id = b.rule_id AND f.region = b.region) AS usd_before
  FROM both_ran b
)
SELECT id, started_at, SUM(usd_now - usd_before) / 1e6 AS usd_change
FROM sums GROUP BY id ORDER BY started_at;

-- 4. How many days each open problem has been open
SELECT rule_id, resource_id, first_seen_at,
       ROUND(julianday('now') - julianday(first_seen_at), 1) AS days_open
FROM lifecycle WHERE resolved_at IS NULL ORDER BY days_open DESC;

-- 5. Checks that failed
SELECT s.started_at, c.rule_id, c.region, c.error
FROM checks c JOIN scans s ON s.id = c.scan_id
WHERE c.status = 'failed' ORDER BY s.started_at DESC;
