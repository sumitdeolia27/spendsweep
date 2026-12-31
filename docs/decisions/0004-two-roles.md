# Why two roles

A scan runs every night with nobody watching. A fix runs rarely, with a person in front of it. They
should not have the same power.

| | Scanner | Fixer |
|---|---|---|
| Used by | every scan, also the one on GitHub | `fix`, `undo` and `backups prune`, also their dry runs |
| May | read | read, change resources tagged `spendsweep-fix=allow`, and delete its own backups |
| Who may use it | you, and the `main` branch on GitHub | only you |

Our own code also checks the tag. But code can have a bug, and then AWS still says no. We tried it
in the lab: with the plain AWS CLI, the fixer role could not delete a disk without the tag.

The fixer cannot add the tag to an existing resource. Otherwise it could give itself permission.

**What it costs us:** one more policy to keep up to date, and a new kind of fix needs a change in
two places.
