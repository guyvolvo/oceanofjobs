# Runs the fast re-poll cycle on an EventBridge schedule, replacing
# scrape-fast.yml's GitHub Actions schedule: trigger -- see
# scrape_handler.py's own docstring for why that had to go.
#
# The zip built here is a placeholder containing just scrape_handler.py at
# infra-apply time, no probe.py/loader/requests. deploy-scrape-lambda.yml
# (GitHub Actions) ships the real package via `aws lambda update-function-code`,
# same split as api.tf.

data "archive_file" "scrape_fast" {
  type        = "zip"
  source_file = "${path.module}/../scrape_handler.py"
  output_path = "${path.module}/build/scrape-fast.zip"
}

resource "aws_iam_role" "scrape_fast_lambda" {
  name                 = "${var.project_name}-scrape-fast-lambda"
  permissions_boundary = aws_iam_policy.role_boundary.arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "scrape_fast_lambda" {
  name = "${var.project_name}-scrape-fast-lambda-policy"
  role = aws_iam_role.scrape_fast_lambda.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Without ListBucket, S3 answers 403 AccessDenied rather than 404
        # for a key that does not exist yet, which is how every
        # partition's first write died silently. See s3_pull, which now
        # also treats that 403 as absent. Scoped by prefix, so this still
        # cannot enumerate the rest of the bucket.
        Sid      = "ListOwnPrefixes"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.data.arn
        Condition = {
          StringLike = { "s3:prefix" = ["jobs-partition-*", "descriptions/*"] }
        }
      },
      {
        # Partition & Merge (2026-09-08): this Lambda now writes its own
        # shard's jobs-partition-{N}.db instead of the shared jobs.db --
        # see load_to_sqlite.py's --key and --skip-known, scrape_handler.py's
        # own docstring. known.json stays read-only here (this Lambda still
        # downloads it directly to pick a shard; --skip-known means it never
        # writes it back). jobs.db itself is left in the grant, unused, as
        # a rollback path during the cutover -- drop once jobs-read.db has
        # been live and verified for a while.
        Sid    = "PartitionsAndKnownReadWrite"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject"]
        Resource = [
          "${aws_s3_bucket.data.arn}/jobs.db",
          "${aws_s3_bucket.data.arn}/jobs-partition-*",
          # descriptions/*: written by load_to_sqlite.py when a job's
          # description is new or changed (loader/descriptions.py).
          "${aws_s3_bucket.data.arn}/descriptions/*",
          # deltas/*: one fragment per sweep, holding only the companies
          # that changed. Replayed into jobs-read.db by the applier.
          "${aws_s3_bucket.data.arn}/deltas/*",
          # scrape-state.json.gz: per-board next-poll times and
          # conditional-GET validators, one object read and
          # conditionally rewritten once per sweep. 29KB gzipped for
          # 3,400 boards, against the 286,000 DynamoDB read units a day
          # it replaces.
          "${aws_s3_bucket.data.arn}/scrape-state.json.gz",
          "${aws_s3_bucket.data.arn}/known.json",
          # watched-domains.json: read-only here. Written by the
          # maintenance Lambda after it evaluates alerts; this Lambda
          # only asks who is being waited on. A read that fails is not an
          # error, it means nobody gets the fast lane this tick.
          "${aws_s3_bucket.data.arn}/watched-domains.json",
          # worker-claim.json: read-only here. Which boards the box's
          # scrape worker owns (scrape_state.worker_owns); this Lambda
          # skips them. Without this the read fails, load_claim treats it
          # as no claim, and both would poll the same boards (caught
          # before the trial worker started, 2026-10-08).
          "${aws_s3_bucket.data.arn}/worker-claim.json",
          # salary-matrix.json: read once per container, never written
          # here. Rebuilt daily by build-salary-matrix.yml, which is why
          # probe.py downloads it rather than reading a bundled copy that
          # would freeze at whatever the last deploy caught. Losing this
          # object costs listings their learned estimate and nothing
          # else, so probe.py swallows every failure reading it.
          "${aws_s3_bucket.data.arn}/salary-matrix.json",
          # status.json: this Lambda's own real-time phase, written at
          # each stage (scraping/loading/sending alerts/idle/error) --
          # see scrape_handler.py's _write_status. Best-effort, never
          # allowed to fail the actual run, but still needs write access.
          "${aws_s3_bucket.data.arn}/status.json",
          # descriptions/*: written by load_to_sqlite.py when a job's
          # description is new or changed (loader/descriptions.py).
          "${aws_s3_bucket.data.arn}/descriptions/*",
        ]
      },
      {
        # Conditional-poll validators, read before the probe step and
        # written back after it. BatchGetItem/BatchWriteItem because a
        # shard is up to SHARD_SIZE companies and one round trip beats
        # fifty; the singular forms are the fallback path for a partial
        # batch response, which DynamoDB is allowed to return.
        Sid    = "ReadWriteScrapeState"
        Effect = "Allow"
        Action = [
          # Scan only, and only once: the poll state moved into a single
          # gzipped S3 object, and this table is now read exactly when
          # that object is missing, to seed it rather than discard every
          # validator at once. See loader/scrape_state.py's load().
          # The table and this grant can both go once the object exists.
          "dynamodb:Scan",
        ]
        Resource = aws_dynamodb_table.scrape_state.arn
      },
      {
        # alerts.py: full scan + per-alert watermark update, run once
        # per fast-poll cycle after the loader step above.
        Sid      = "EvaluateAlerts"
        Effect   = "Allow"
        Action   = ["dynamodb:Scan", "dynamodb:UpdateItem"]
        Resource = aws_dynamodb_table.alerts.arn
      },
      {
        # Reported live: every alert digest failed with AccessDenied on
        # 'ses:SendEmail' against the *recipient's* identity ARN, not
        # the sender's -- this account is still in the SES sandbox
        # (confirmed via `aws sesv2 get-account`), and sandbox mode
        # requires IAM authorization against both identities in a send,
        # not just the verified sending domain. Alert recipients are
        # arbitrary Cognito users' own email addresses, impossible to
        # enumerate as fixed Resource ARNs ahead of time -- Resource:*
        # is the standard pattern for exactly this shape. Not a
        # broadened blast radius in practice: the action itself only
        # ever sends mail, and SES's own identity verification (plus
        # the sandbox's verified-recipient requirement, until
        # production access is granted) remains the real boundary on
        # what can actually go out, regardless of what this policy allows.
        Sid      = "SendAlertDigests"
        Effect   = "Allow"
        Action   = ["ses:SendEmail"]
        Resource = "*"
      },
      {
        Sid      = "Logs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:${var.aws_region}:*:log-group:/aws/lambda/${var.project_name}-scrape-fast*"
      }
    ]
  })
}

resource "aws_lambda_function" "scrape_fast" {
  # Cost allocation. Without this the whole Lambda line arrives as one
  # number and splitting it takes a CloudWatch Logs Insights query.
  tags = { component = "scraper" }

  function_name = "${var.project_name}-scrape-fast"
  role          = aws_iam_role.scrape_fast_lambda.arn
  handler       = "scrape_handler.lambda_handler"
  runtime       = "python3.13"
  # Graviton. Same code, same Python, about 20% less per GB-second, and
  # every package here is either pure Python or installed for this
  # architecture explicitly (see deploy-scrape-lambda.yml). Nothing in
  # this project touches a native x86 dependency.
  architectures    = ["arm64"]
  filename         = data.archive_file.scrape_fast.output_path
  source_code_hash = data.archive_file.scrape_fast.output_base64sha256
  memory_size      = var.scrape_fast_memory_mb
  timeout          = var.scrape_fast_timeout_s

  # Was 1024 the same day: true that VACUUM's own ~2x-DB-size scratch
  # need doesn't apply anymore (see load_to_sqlite.py's --skip-vacuum),
  # but jobs.db still has to be downloaded in full regardless of shard
  # size, and it passed 795MB a few hours later -- barely 230MB of
  # margin left for everything else in /tmp. Bumped to 3008MB, same
  # number and same reasoning as scrape_workday's own same-day fix.
  ephemeral_storage {
    size = 3008
  }

  # Tried reserved_concurrent_executions = 1 here (a run pulls jobs.db
  # from S3, upserts, pushes it back -- not atomic, so two overlapping
  # invocations could race and silently drop one's updates). Rejected
  # live: this AWS account's total Lambda concurrency quota is low
  # enough (looks capped around 10-11) that reserving even 1 for a
  # single function violates AWS's own enforced 10-unreserved minimum
  # account-wide. Would need a Service Quotas increase request first,
  # not something Terraform can route around. Left unset for now --
  # the 5-minute schedule below still has real margin (a full run
  # measured 103.85s, well under 300s) even without this belt-and-
  # suspenders protection, just without the hard guarantee.

  environment {
    variables = {
      DATA_BUCKET        = aws_s3_bucket.data.bucket
      ALERTS_TABLE       = aws_dynamodb_table.alerts.name
      SCRAPE_STATE_TABLE = aws_dynamodb_table.scrape_state.name
      ALERTS_FROM_EMAIL  = var.alerts_from_email
      SITE_ORIGIN        = "https://${var.domain_name}"
      # Threads hold one board each; 20 fits 2048MB (see scrape_fast_memory_mb).
      PROBE_WORKERS = "20"
    }
  }

  # Unlike the API Lambda's placeholder (which zips the whole real api/
  # dir, so it's functionally equivalent to what deploy-api.yml ships),
  # this one is genuinely incomplete -- just scrape_handler.py, no
  # probe.py/loader/requests, since Terraform's archive_file can't run
  # pip. A later `terraform apply` picking up on that hash difference
  # would silently overwrite deploy-scrape-lambda.yml's real deployed
  # code with a build missing probe.py entirely, breaking every
  # scheduled run until the next code push -- happened once already
  # (2026-09-04). ignore_changes makes code exclusively the deploy
  # workflow's, matching the intent above, not just the placeholder
  # zip's initial-create purpose.
  lifecycle {
    ignore_changes = [filename, source_code_hash]
  }
}

resource "aws_cloudwatch_log_group" "scrape_fast_lambda" {
  name              = "/aws/lambda/${aws_lambda_function.scrape_fast.function_name}"
  retention_in_days = 14
}

resource "aws_cloudwatch_event_rule" "scrape_fast_schedule" {
  name        = "${var.project_name}-scrape-fast-schedule"
  description = "Fires the fast re-poll Lambda -- each invocation only handles one shard (see scrape_handler.py), not a full re-poll."
  # Was 5 minutes, cut to 20 the same day (2026-09-08) as an interim
  # tradeoff: sharding decoupled the PROBE cost from company count, but
  # not load_to_sqlite.py's own pull-modify-push cycle, which downloaded
  # and uploaded the FULL jobs.db on every invocation regardless of shard
  # size, and this project has a hard <$5/month ceiling with no room to
  # exceed it even temporarily. Restored to 5 minutes the same day, once
  # Partition & Merge shipped: this Lambda now writes its own small
  # jobs-partition-{N}.db (see scrape_handler.py, load_to_sqlite.py's
  # --key/--skip-known), so cost no longer scales with jobs.db's total
  # size at all -- back to 5 minutes is projected CHEAPER than the 20-
  # minute interim cut was (partition-merge.html §03: 156,000 vs 286,000
  # GB-s/mo), not a tradeoff this time.
  # 15 minutes since 2026-11-01: at 5 the sweep alone was ~$23/month
  # past the free tier. Boards keep their own 3-20 minute intervals
  # (scrape_state.due); a due board now waits for the next sweep.
  # 20 minutes since 2026-12-08. At 30 (from 2026-12-01, to save money)
  # the US evening peak left up to 7,000 boards waiting and new jobs took
  # 3-4 hours to appear (#90). 20 costs about $3 a month more than 30.
  schedule_expression = "rate(20 minutes)"
}

resource "aws_cloudwatch_event_target" "scrape_fast_schedule" {
  rule = aws_cloudwatch_event_rule.scrape_fast_schedule.name
  arn  = aws_lambda_function.scrape_fast.arn
}

resource "aws_lambda_permission" "allow_eventbridge" {
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.scrape_fast.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.scrape_fast_schedule.arn
}

# No automatic retries: a retry of a failed sweep would overlap the next
# five-minute schedule, which is already the retry. See the same resource
# in scrape_workday_lambda.tf for what the default of two cost there.
resource "aws_lambda_function_event_invoke_config" "scrape_fast" {
  function_name                = aws_lambda_function.scrape_fast.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}
