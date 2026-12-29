# Why SQLite

SpendSweep needs a memory: which problems are new, how long one has been open, and what a fix must
restore if you undo it. All of that is in one SQLite file.

- There is nothing to install or run. Python contains SQLite, so the demo works at once.
- One scan writes at a time, and that is all SQLite allows. A second fix at the same moment is
  refused, and the Kubernetes job never starts while the last one is still running.
- The questions are easy in SQL. [queries.sql](../queries.sql) finds, for example, how many days
  each problem has been open.
- Money is stored as whole micro-dollars. $72.84 is `72840000`, so SQL adds it without rounding.

**What it costs us:** two computers cannot share the file. The nightly scan on GitHub starts with an
empty one each time, so its message cannot say what is new since yesterday.

**When to change it:** when several people or accounts need the same history. Then it should be
PostgreSQL. Only `store.py` contains SQL.
