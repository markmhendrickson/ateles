# Fly jobs: Neotoma reads beside web search

Operator ruling, 2026-12-10: a cloud (Fly) job for a named role may hold
Neotoma read tools and web search together. It is off for every role by
default.

## Switch

`APIS_FLY_CLOUD_WEB_NEOTOMA_READS` in the dispatcher's environment is a
comma-separated list of exact, lowercase role names. Only a named role can
qualify. Unset, empty or any malformed entry names no role. Read at each job
build in `execution/daemons/apis/fly_runner.py`; merging the code changes no
job.

## Before switching it on

Do not name a role until the operator has recorded that the prerequisite is
met. The details of that review are kept in the private task record, not here.
