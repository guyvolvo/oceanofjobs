# Cutover runbook

Moving the API and the applier from Lambda to the box. Every command
here has been run against the real box except the ones marked as the
cutover itself, and the unit and path names are copied from the machine
rather than remembered.

The traffic switch is one Cloudflare rule and the rollback is deleting
it. Everything else is preparation and ordering.

## Order matters, and here is why

The dangerous window is the one where both appliers are live. They read
the same delta queue and the same alert table, so if both run they both
delete fragments the other needed and both send every digest. The flag
`OTJ_PRIMARY` is what stops the box doing those things, so the Lambda
has to stop *before* the flag goes on, not after.

Traffic moves last. Until the Cloudflare rule exists, the box can be
fully in charge of the data while the live site still reads the
Lambda's snapshot, which is a safe place to sit and check things.

## Before you start

    # row parity against the live snapshot
    sqlite3 /var/lib/otj/jobs.db "select count(*) from jobs;"
    curl -s https://oceanofjobs.com/api/health | python3 -c "import sys,json;print(json.load(sys.stdin)['jobs_total'])"

    # the two rehearsals, both green
    sudo -u ubuntu bash -c 'set -a; . /etc/otj-api.env; set +a; SNAPSHOT_KEY=backups/test-snapshot.db /srv/otj/venv/bin/python /srv/otj/app/box/publish_snapshot.py'
    litestream restore -o /tmp/restore-test.db -config /etc/litestream.yml /var/lib/otj/jobs.db
    sqlite3 /tmp/restore-test.db "pragma quick_check; select count(*) from jobs;"

## 1. Stop the Lambda applier

Disable the schedule, then wait for anything in flight. The function
stays deployed, which is what makes the rollback in the last section
possible.

    aws events disable-rule --name iljobs-scrape-maintenance-schedule
    # wait until no invocation is running
    aws logs tail /aws/lambda/iljobs-scrape-maintenance --since 10m --format short | tail -3

## 2. Let the box catch up

The fetcher has been spooling all along, so the box already holds every
fragment the Lambda has not deleted. Give it a few minutes to drain
before it becomes the only writer.

    ls /var/lib/otj/deltas/*.json | wc -l      # should fall to 0
    sudo journalctl -u otj-apply -n 5 --no-pager

## 3. Make the box primary

Five env changes, not one. `OTJ_PRIMARY` turns on alerts, fragment
deletion, archiving and the status files; `FRONTEND_BUCKET` is what the
bootstrap, explore and sitemap publishers write to;
`PRECOMPUTED_PREFIX` has to go, because it currently points at
`precomputed-box/` so the two appliers could not overwrite each other,
and from here the box should write the real one.

`COGNITO_ISSUER` and `COGNITO_AUDIENCE` are the two the first cutover
missed, and missing them is silent. The API Gateway used to verify the
bearer token before the Lambda ever saw it; on the box that job belongs
to `_claims()` in `api/serve.py`, which returns None the moment either
is unset. Every `/api/me/*` route then answers 401 with nothing in the
log, so saved jobs, alerts and the CV analyser all come back empty
rather than broken, and the pages say so in their own words. It ran
that way from the cutover until 2026-09-24.

    sudo sed -i '/^PRECOMPUTED_PREFIX=/d' /etc/otj-api.env
    printf 'OTJ_PRIMARY=1\nFRONTEND_BUCKET=iljobs-frontend-876913698688\n' | sudo tee -a /etc/otj-api.env
    printf 'COGNITO_ISSUER=https://cognito-idp.il-central-1.amazonaws.com/il-central-1_0vIcqqXyg\nCOGNITO_AUDIENCE=5021pv23cp3udp1uaq34tp38mb\n' | sudo tee -a /etc/otj-api.env
    sudo systemctl restart otj-api
    sudo systemctl start otj-apply.service     # force one now rather than waiting for the timer
    sudo journalctl -u otj-apply -n 20 --no-pager

Expect the apply line to report `cleared N`, `alerts N checked`, and
`published N`. If it reports `cleared 0` the flag did not take.

The box's own IAM role needs the same treatment, and for the same
reason: it was written for the alert evaluator, which only ever scans
alerts and stamps `last_notified_at`, so it carries Scan, UpdateItem,
GetItem and Query. The API routes the cutover moved onto the box also
write and delete, and the Lambda they came from had both
(`infra/lambda.tf`). Without them, saving a profile, creating an alert
and un-saving a job each return 500 while every read still works, so the
account page looks alive and quietly refuses every change. Fixed
2026-09-24.

    aws iam get-role-policy --role-name otj-box-experiment       --policy-name primary-applier --profile openmarket-tf       --query "PolicyDocument.Statement[?contains(to_string(@),'dynamodb')].Action" --output text
    # expect: DeleteItem GetItem PutItem Query Scan UpdateItem

The role is not in terraform. A rebuilt box gets none of this.

Check the auth separately, because nothing above covers it. Signed in,
`/api/me/saved` answers 200; the log shows `jwt rejected: ...` for a
bad token and nothing at all for a good one. A run of 401s with no
`jwt rejected` line beside them means the two Cognito variables are
missing again.

    journalctl -u otj-api --since '-1h' | grep '/api/me/' | grep -c ' 401 '

## 4. Turn on the snapshot publisher

Hourly during the rollback window, not daily. A rollback restores the
Lambda to whatever is in `jobs-read.db`, so that file's age is the data
you would lose, and the deltas that would have filled the gap have been
deleted by the box. Hourly makes the worst case an hour. Daily is
correct only once the Lambda is retired.

The window ended on 2026-11-29: the override below was removed and the
snapshot runs daily at 03:20 UTC again. Each hourly run rewrote the 2 GB
database and uploaded it, about 8 minutes of disk every hour. Run these
lines only for a new cutover.

    sudo mkdir -p /etc/systemd/system/otj-snapshot.timer.d
    printf '[Timer]\nOnCalendar=\nOnCalendar=hourly\n' | sudo tee /etc/systemd/system/otj-snapshot.timer.d/rollback-window.conf
    sudo systemctl daemon-reload
    sudo systemctl enable --now otj-snapshot.timer

Company names (added 2026-09-25). Names are resolved into
company-names.json in S3 and were only ever applied by the Lambda merge;
the box needs its own pass or every name resolved after cutover goes
nowhere, which is how 89% of listings came to show a bare domain.

    sudo tee /etc/systemd/system/otj-names.service >/dev/null <<'EOF'
    [Unit]
    Description=Ocean of Jobs: resolve company names and stamp them on the box
    [Service]
    Type=oneshot
    User=ubuntu
    WorkingDirectory=/srv/otj/app
    EnvironmentFile=/etc/otj-api.env
    ExecStart=/bin/sh -c '/srv/otj/venv/bin/python resolve_company_names.py --bucket "$DATA_BUCKET" --limit 1500 && /srv/otj/venv/bin/python box/apply_company_names.py'
    EOF
    sudo tee /etc/systemd/system/otj-names.timer >/dev/null <<'EOF'
    [Unit]
    Description=Daily company-name resolve and apply
    [Timer]
    OnCalendar=*-*-* 04:10:00 UTC
    Persistent=true
    [Install]
    WantedBy=timers.target
    EOF
    sudo systemctl daemon-reload && sudo systemctl enable --now otj-names.timer

The box's role (otj-box-experiment, inline policy primary-applier, not
in terraform) also needs s3:PutObject on
`arn:aws:s3:::<data-bucket>/company-names.json`, beside merge-status.json
in the same statement. Without it the resolver's final put is refused
and, until 2026-09-25, a whole batch was lost; it now writes
`/var/lib/otj/company-names.json` first and the apply reads that, so a
missing grant only delays the S3 sync. Granted by hand 2026-09-25.
    sudo systemctl start otj-snapshot.service
    sudo journalctl -u otj-snapshot -n 5 --no-pager

## 5. Move the traffic

A Cloudflare origin rule, on the `oceanofjobs.com` zone. The paths the
box serves:

    /api/*        except /api/auth/*
    /job/*
    /company/*

There is no `/api/v1`. The API has never carried a version prefix, and
a rule written against one matches nothing, which looks exactly like a
cutover that silently did not happen.

`/api/auth/github/callback` and `/api/auth/email/start` belong to a
different Lambda behind API Gateway and must keep going to CloudFront.
Excluding them is the whole reason this stays simple.

Expression:

    (http.host eq "oceanofjobs.com" and
     (starts_with(http.request.uri.path, "/api/") or
      starts_with(http.request.uri.path, "/job/") or
      starts_with(http.request.uri.path, "/company/")) and
     not starts_with(http.request.uri.path, "/api/auth/"))

Origin: `box.oceanofjobs.com`.

## 6. Check

    for p in "/api/health" "/api/jobs?limit=5&roles=tech" "/api/jobs?limit=5&search=grpc" "/api/facets?country=IL" "/api/stats"; do
      curl -s -o /dev/null -w "$p %{http_code} %{time_total}s\n" "https://oceanofjobs.com$p&_=$RANDOM"
    done

`search=grpc` is the one to watch: it returns 0 on the Lambda stack and
about 1,358 on the box, so it tells you which origin answered without
looking at a header.

Then sign in on the live site, which exercises `/api/auth/*` going to
CloudFront and `/api/me/*` going to the box with a Cognito token the
box verifies itself.

## Rollback

Traffic first, which is instant and fixes the visible thing:

    # delete the Cloudflare origin rule

Then hand the data back:

    sudo sed -i '/^OTJ_PRIMARY=/d' /etc/otj-api.env
    sudo systemctl restart otj-api
    aws events enable-rule --name iljobs-scrape-maintenance-schedule

The Lambda resumes from `jobs-read.db`, which the box has been
publishing hourly, so it starts at most an hour stale and catches up
from the deltas written since. The box keeps running and keeps
spooling, so nothing has to be rebuilt to try again.

## After a week

- Retire `iljobs-api` and `iljobs-scrape-maintenance`, and drop the
  maintenance packaging from `deploy-scrape-lambda.yml`.
- Retire `deploy-api.yml`; `deploy-box.yml` already covers the same
  paths.
- Put the snapshot publisher back on daily by removing the drop-in.
- Import the box into Terraform and replace `var.box_instance_id` with
  `aws_instance.box.id`.

## Metrics permission (2026-09-30)

box/metrics.py puts `SourceFreshnessMinutes` and `PendingFragments` to
CloudWatch (namespace `OceanOfJobs`) on every publish tick, and
infra/alarms.tf alarms on them. The box's instance role
(`otj-box-experiment`) is not in Terraform, so the permission was
attached by hand:

    aws iam put-role-policy --role-name otj-box-experiment --policy-name otj-box-metrics \
      --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow",
      "Action":"cloudwatch:PutMetricData","Resource":"*",
      "Condition":{"StringEquals":{"cloudwatch:namespace":"OceanOfJobs"}}}]}'

A rebuilt box needs the same, or every source alarm fires for missing
data within half an hour of the switch.

## Growth permission (2026-10-03)

box/growth.py counts accounts for the Grafana growth dashboard by
listing the user pool, with no attributes, so only creation dates come
back. Attached by hand like the metrics one:

    aws iam put-role-policy --role-name otj-box-experiment --policy-name otj-box-growth       --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow",
      "Action":["cognito-idp:ListUsers","cognito-idp:DescribeUserPool"],
      "Resource":"arn:aws:cognito-idp:il-central-1:876913698688:userpool/il-central-1_0vIcqqXyg"}]}'

Without it the dashboard's account panels go empty and nothing else
changes.

## Search terms permission (2026-10-04)

api/events.py writes the board's search terms to the `/iljobs/searches`
log group (infra/search_log.tf) for the growth dashboard's tables:

    aws iam put-role-policy --role-name otj-box-experiment --policy-name otj-box-searches       --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow",
      "Action":["logs:CreateLogStream","logs:PutLogEvents"],
      "Resource":"arn:aws:logs:il-central-1:876913698688:log-group:/iljobs/searches:*"}]}'

Without it the search tables stay empty; the counts are unaffected.

## Scrape worker trial (2026-10-06)

The scrape-fast Lambda passed the free tier five days into October:
3GB held for about 90 seconds of every five minutes, billed whether it
computes or waits. box/scrape_worker.py does the same sweep continuously
on the box, a hundred due boards at a time on 8 threads (about 110MB),
with no tick to wait for. It owns only the boards worker-claim.json
gives it and the Lambda skips those (scrape_state.worker_owns), so it
moves over a slice at a time and can move back.

The pass mark is the site, not the worker's size: request times and
disk stalls with the worker running against a window without it, read
with box/trial_metrics.py.

Request times in the access log, so there is a p95 to compare. %% is
systemd's escape for %; it restarts the API (a second or two):

    sudo mkdir -p /etc/systemd/system/otj-api.service.d
    printf '[Service]\nExecStart=\nExecStart=/srv/otj/venv/bin/gunicorn -w 2 --threads 4 -b 0.0.0.0:8000 --access-logfile - --access-logformat '"'"'%%(h)s %%(l)s %%(u)s %%(t)s "%%(r)s" %%(s)s %%(b)s "%%(f)s" "%%(a)s" %%(L)s'"'"' --timeout 120 serve:app\n' | sudo tee /etc/systemd/system/otj-api.service.d/timing.conf
    sudo systemctl daemon-reload && sudo systemctl restart otj-api

The one-minute sampler:

    printf '[Unit]\nDescription=Ocean of Jobs trial metrics sample\n[Service]\nType=oneshot\nUser=ubuntu\nWorkingDirectory=/srv/otj/app\nExecStart=/srv/otj/venv/bin/python box/trial_metrics.py sample\n' | sudo tee /etc/systemd/system/otj-trial.service
    printf '[Unit]\nDescription=Trial metrics every minute\n[Timer]\nOnBootSec=60\nOnUnitActiveSec=60\nAccuracySec=5\n[Install]\nWantedBy=timers.target\n' | sudo tee /etc/systemd/system/otj-trial.timer
    sudo install -d -o ubuntu -g ubuntu /var/lib/otj-trial
    sudo systemctl daemon-reload && sudo systemctl enable --now otj-trial.timer

Disabled on 2026-11-29 (`systemctl disable --now otj-trial.timer`), since the
trial ended on 2026-10-09. The samples it took are still in
/var/lib/otj-trial/samples.csv. Enable it again for the next trial.

The worker's own state object needs writing; everything else it reads
or writes (known.json, the Lambda's state for seeding, deltas/) the box
role already covers:

    aws iam put-role-policy --role-name otj-box-experiment --policy-name otj-box-scraper --profile openmarket-tf \
      --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":"s3:PutObject",
      "Resource":"arn:aws:s3:::iljobs-data-876913698688/scrape-state-worker.json.gz"}]}'

The worker unit. Its own throwaway user (DynamicUser) that can write only
its state directory, never /var/lib/otj; capped at 600MB so the kernel
kills it rather than anything the site needs; half a CPU at the lowest
CPU and disk priority:

    printf '[Unit]\nDescription=Ocean of Jobs scrape worker\nAfter=network-online.target\n[Service]\nType=simple\nDynamicUser=yes\nStateDirectory=otj-scrape\nWorkingDirectory=/srv/otj/app\nEnvironmentFile=/etc/otj-api.env\nExecStart=/srv/otj/venv/bin/python -u box/scrape_worker.py\nRestart=always\nRestartSec=5\nMemoryMax=600M\nMemoryHigh=500M\nCPUQuota=50%%\nNice=15\nIOSchedulingClass=idle\nProtectSystem=strict\nProtectHome=yes\nNoNewPrivileges=yes\nPrivateTmp=yes\n[Install]\nWantedBy=multi-user.target\n' | sudo tee /etc/systemd/system/otj-scrape.service
    sudo systemctl daemon-reload && sudo systemctl enable --now otj-scrape

Give it a tenth of the boards, then more once a window looks clean:

    echo '{"fast": {"mod": 10, "keep": [0]}}' | aws s3 cp - s3://iljobs-data-876913698688/worker-claim.json --profile openmarket-tf
    # half: "keep": [0,1,2,3,4]; all: {"fast": {"mod": 1, "keep": [0]}}

Back out: delete worker-claim.json (the Lambda takes every board back on
its next tick) and `sudo systemctl disable --now otj-scrape`.

Compare windows:

    /srv/otj/venv/bin/python box/trial_metrics.py report --since "2026-10-06 12:00" --until "2026-10-07 12:00"

