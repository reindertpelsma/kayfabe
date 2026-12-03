# Owner deployment and independent cleanup

STATUS: LIVE, 2026-11-07. The sections "Result store (D1)", "Tiers and the release run" (both added
2026-11-05), "Evidence bucket" (added 2026-11-06) and "Public logs and run reports" (added 2026-11-07)
describe deployments that have not been run.
2026-11-12: the section "Release rehearsal (2026-11-12)" at the end is source in a draft PR
(`claude/release-rehearsal-20261112`), not merged, not deployed, no hardware run.

[CODE READ: wrangler.toml, deployment.json, deploy.mjs] The owner/controller deploys; no round
performs a deployment or a provider call. Keep `RENTING_ENABLED=false` until acceptance.
`main = "src/index.js"`: wrangler bundles the source with the lockfile-pinned dependencies (there
is no project linker), and `deploy.mjs` uploads only a bundle whose SHA-256 equals
`deployment.json`. No Cloudflare token belongs in GitHub.

## Provider recovery and middle pin (2026-11-09)

[CODE READ: defaults.json, src/provider-policy.js, src/index.js, src/ledger.js, runner.py]
Status protocol 7 carries provider-attempt receipts and prefix-only rental facts.
The default pre-report session permits eight attempts within 90 minutes, preserving
all original spend and runtime caps. Fatal provider signatures need confirmation;
reported failures cannot authorize replacements. Provider penalties decay rather
than becoming permanent exclusions. Middle checks prefer AD102, AD103, AD104 and
AD106, in that order; `PINNED_MIDDLE_DIES=[]` restores rotation. See
[provider recovery](docs/PROVIDER_RECOVERY.md) for variables, attribution, output
redaction, storage bounds and API-outage limits. This source change does not deploy.

## Authorization policy

[CODE READ: src/index.js, src/github.js, src/workflow-authority.js; owner rulings 2026-10-23
19:10 and 19:25] The whole rule is:

> Worker authorizes: signed identity + pinned workflow + triggering_actor == owner +
> sha == run head. YAML decides when to run.

- **Signed identity.** jose 6.2.13 (`jwtVerify` + `createRemoteJWKSet`, `src/oidc.js`): RS256
  only, issuer, audience (RFC 7519: the Worker URL, or an array containing it), `iat`, `nbf` and
  `exp` required, `iat` at most 600 s old, 30 s clock tolerance; keys from GitHub's JWKS, cached
  1 h, unknown-kid refetch at most once per 60 s cooldown. Then the Worker checks repository,
  repository id, owner id, environment subject, `ref == refs/heads/master`, numeric run id and
  attempt. (The hand-written verifier's `exp - iat <= 3600` bound is gone: `iat` age bounds use.)
- **Pinned workflow.** `job_workflow_ref == workflow_ref` and it is exactly this repository's
  `gpu-vast.yml@refs/heads/master` (events `pull_request_target` and `push`) or
  `gpu-vast-sweep.yml@refs/heads/master` (event `workflow_dispatch`, sweep profile only).
- **One exact attempt read.** `GET actions/runs/<id>/attempts/<attempt>` uses the signed
  numeric run id and attempt. It must match id, attempt, event and `in_progress`, name
  this repository as both `repository` and `head_repository` (fork heads refuse: the safer
  choice), and have `triggering_actor.id == OWNER_GITHUB_ID`. That also covers an owner re-run
  of someone else's run.
  There is no attempt-3 ceiling. Admission does not cache this read; the latest-run resource
  can describe a previous attempt during a rerun. A 401 logs a fixed `github:run:<field>` code,
  without the field value. See [rerun diagnosis](../../docs/howto/ops/vast-rerun-auth.md).
- **Tested commit.** The requested `tested_sha` must equal the run's `head_sha`. For `push` the
  OIDC `sha` must equal it too. MEASURED 2026-10-23 (read-only `gh api` on public
  `github/docs` `pull_request_target` runs, PR #46406): the
  run's `head_sha` is the PR head, while the OIDC `sha`/`workflow_sha` name the base commit, so
  those claims are not compared for that event.
- The rent body is exactly `runner_nonce`, `tested_sha`, `profile`, `remaining_seconds` and
  optional `preferences` (owner ruling 2026-10-24: `pr_number` is refused, and the status object
  has no `pr`). `remaining_seconds` (edits3 B1, a whole number 0 to 86400) is the runner's
  remaining time budget.
- Admission order after the run read (edits3): a prior record of the same run key is returned
  as is; a run key whose spend row exists (its one attempt is spent, also after retention
  removed the record) is `UNAVAILABLE_BUDGET`; a commit that has a commit row is
  `UNAVAILABLE_BUDGET` at once; a run whose `remaining_seconds` is less than the hard limit plus
  `admissionMarginMinutes` (5) is `NOT_ELIGIBLE` with reason `RUNNER_TIME`. Only then does a
  newer run supersede the older runs of its branch and the caps answer BUSY. None of these
  refusals closes another run.
- Commit gap, exactly: the commit row lives 30 days from the start of the rental (or
  `SHA_GAP_HOURS` if that is longer) and is removed when the create failed or when the run ended
  as an unusable rental (see "gpu-vast hardening" at the end: a provider fault with no box report
  and no replacement left). So a first-attempt
  run key (`run_attempt` 1) of a commit tested in the last 30 days is refused, whatever
  `SHA_GAP_HOURS` says. The 24 h gap applies only to a re-run of the same commit (`run_attempt`
  above 1). The spent-key refusal lasts while the spend row exists: the row is pruned 30 days
  after its run ended.
- When to run (branches, drafts, docs-only paths) lives only in `gpu-vast.yml` and the trusted
  BASE helper `trigger-policy.mjs`.

**Warning.** Owner-triggered events on someone else's PR (Reopen, Ready for review or Update
branch, or an owner re-run) make the owner the `triggering_actor`, so they authorize that PR's
current head commit, reviewed or not. If that is not wanted, add a YAML filter before enabling
renting: run `pull_request_target` only for owner-authored PRs, or only when an owner-applied
label is present. This round adds no such filter (owner decision).

[CODE READ: owner rulings 19:10/19:25] Removed from the shipping code (each retired item is
ignored if still configured):
- retired: review/approval lookups and `APPROVAL_MODE`, `RENT_DRAFTS`, `ALLOWED_BASE_BRANCHES`;
- retired: Worker `PATH_SKIP_PATTERNS` (path policy is YAML-only), PR lookups and PR authority;
- retired: the dispatch `sha` input, sweep `tested_sha` and owner branch-copy workflow authority;
- retired: MANUAL state, `/hold` box route, owner `/stop-timer` route and `MANUAL_CEILING_MINUTES`;
- retired: the Worker Access JWT switch and `ACCESS_*` vars (the box Access pair pass-through
  returned on 2026-10-23 21:45; see *Cloudflare Access* below).

Owner `stop`, `stop-all` and the box `kf-box-kill` switch remain. [CODE READ: runner.py; owner
ruling 2026-10-24 item 4] Right after the final log pages pass the cursor/hash check the runner
sends a best-effort `POST /stop/<run>`; the Worker destroys at once and keeps the verdict. The
PASS/FAIL grace timer (5/10 minutes) stays as the fallback.
[SUPERSEDED 2026-10-24, edits2 D: the previous text said the grace timer is the only path when
the final fetch fails validation.] An announced result whose final fetch fails the cursor or hash
check, or cannot be read, is stopped as well; only an infrastructure fault before any result
leaves the box to the Worker's timers (paid work survives a Worker outage).

## Build and test

[CODE READ: package.json, package-lock.json] Install first: `npm ci --ignore-scripts` in
`ci/vast-broker` (the tests need the dev dependency `wrangler` too, or `test/bundle.test.js` skips; CI installs it). In
`ci/vast-broker`, run `npm test`; from the repository root, run `node --test ci/vast-broker/test`
(the CI form). Both run the same suite.
`--ignore-scripts` skips the install scripts of esbuild and workerd; their platform binaries
arrive as optional dependencies, and `npm ci` checks every tarball against the lockfile's sha512.

[MEASURED 2026-10-23, wrangler 4.152.0 / esbuild 0.28.2] The reviewed bundle is wrangler's own
output: `wrangler deploy --config wrangler.toml --dry-run --outdir <dir>` writes `<dir>/index.js`
(byte-identical across runs and checkout paths), and its SHA-256 is `bundle_sha256` in
`deployment.json` and `DEPLOYED_BUNDLE_SHA256` in `wrangler.toml` (vars are not part of the
module). `test/bundle.test.js` re-checks this when the dev dependencies are installed. Until 2026-11-23
GitHub CI installed only `--omit=dev` and skipped it, so a stale pin reached `next` (see "Bundle pin
regenerated 2026-11-23" at the end). CI now installs the dev dependencies in `worker-tests` and runs
`scripts/check-bundle-pin.mjs`, which fails instead of skipping, and `scripts/bundle-pin-mutants.mjs`. After any
change under `src/`, `defaults.json` or the lockfile, record the new hash in both files. Preserve
the SQLite LEDGER namespace and migration when updating.

[MEASURED 2026-11-07, J1, local build only] After merging the Windows apps proposal with `next` and applying the required formatter,
two lockfile-pinned wrangler dry-runs emitted the same module SHA-256:
`2dc7308ac2fca1e4542690c71a690ce05bcbff01857065d74d5bdf0a1ca12fc2`.
Both reviewed-source pins are updated under the rule above. This is not a deployment record:
no Worker call, upload, setting change or bundle upload occurred. The Windows apps stage is still opt-in.

## Provider status tolerance (built 2026-11-06, NOT DEPLOYED)

STATUS: LIVE as code, 2026-11-06, on branch `claude/vast-tolerance-20261106`; nothing deployed. The rule,
its constants (`defaults.json`: `providerGoneReadings` 3, `providerGoneWindowSeconds` 120,
`providerGoneSpacingSeconds` 20, `providerQuietSeconds` 660, `providerMessageChars` 120), the worst-case billing exposure (the
close of a really gone instance moves from one reading to 120-180 s for `exited`/`stopped`, and to 11
quiet minutes for ambiguous words and API errors: table in the README) and the close-line format are in [README.md](README.md), section
"Provider status tolerance and close lines". Deploy notes (CODE READ, not run):

- The constants are policy in `defaults.json`, not environment variables, so a deploy cannot disable the
  tolerance by a var; changing them changes the bundle hash.
- The Worker change alters the bundle (`deployment.json`, `DEPLOYED_BUNDLE_SHA256`). master's `runner.py`
  pins the deployed bundle, so the coordinator deploys this Worker only after master carries the new pin.
  Until then the deployed Worker still destroys a box on one non-running reading.
- No ledger migration: new record fields (`providerBad`, `providerFlaps`, `providerAnomalies`,
  `providerRaw`, `providerMsg`, `closeLogged`) are optional, so records written by the old Worker are read
  as "no episode" and a rollback ignores them. A record already ended gets no close line.
- Reading a run after a loss: `grep '\[Worker\] close reason='` in the run log names the reason and the
  provider's last status word; `provider gone:` precedes an `ENDED` close from the tolerance;
  `provider=offline ... (box post accepted)` followed by a surviving run is the flap this change
  tolerates. `close reason=ENDED provider=running` cannot occur (a running status never closes as ENDED).
- The independent reaper and the cron cleanup are unchanged: a record that is `closed` is still destroyed
  by `cleanup()` on every tick, and `/stop-all` and the owner stop do not wait for any window.

## Deploy the main Worker

[CODE READ: package-lock.json; deploy.mjs] Install Node 22+ and run `npm ci --ignore-scripts` in
`ci/vast-broker`: the lockfile pins wrangler 4.152.0 and every transitive package by integrity
(review F6). The helper uses `ci/vast-broker/node_modules/.bin/wrangler`.

Keep public vars in a local file outside the checkout (it is never committed). Example with
placeholders:

```sh
# /path/outside/checkout/broker.vars - KEY=VALUE, public values only
OWNER_GITHUB_ID=<numeric owner id, must equal wrangler.toml>
WORKER_URL=https://ci.kayfabe.dev
```

```sh
node ci/vast-broker/deploy.mjs /path/outside/checkout/broker.vars --dry-run
node ci/vast-broker/deploy.mjs /path/outside/checkout/broker.vars
```

The helper refuses before running wrangler when: the file is inside the checkout (realpath, so a
symlink is followed); a line is not `KEY=VALUE`; a key repeats; a key is not a listed public var
(secret names, `ALLOW_TEST_ISSUER`, `TEST_ISSUER`); a key is a retired `ACCESS_*` var or a
`BOX_ACCESS_*` secret (so an old Access vars file is refused); `OWNER_GITHUB_ID` is missing,
non-numeric or differs from `wrangler.toml`; `deployment.json` and `DEPLOYED_BUNDLE_SHA256`
differ; the toml `WORKER_URL` is not a bare https origin; a vars-file `WORKER_URL` entry is not
a bare https origin or differs from toml; the wrangler at the pinned path is not 4.152.0;
or the module wrangler emits for
`--dry-run --outdir <temp>` does not hash to `deployment.json`. It then uploads exactly that
hash-checked file (`wrangler deploy --no-bundle <temp>/index.js`, so wrangler does not bundle twice)
with one `--var KEY:VALUE` per entry, runs wrangler with `WRANGLER_SEND_METRICS=false`, and
redacts every value from wrangler's output; refusals name a key or line number, never a value.
`WRANGLER=<path>` selects another binary of the same version (tests use a fake).

[INFERRED: wrangler 4.152.0 `deploy --help`] Without `--keep-vars`, a deploy replaces dashboard
vars with the toml plus `--var` values, so every public var must be in `wrangler.toml` or the vars
file. `OWNER_GITHUB_ID=229738317` is committed in `wrangler.toml` (a public account id, V1); a
deploy without it refuses rentals with `CONFIG_VAR:OWNER_GITHUB_ID` and the cron logs
`cleanup_config_error` instead of silently cleaning nothing.

Boolean vars (review of PR #269, R3, CODE READ and tested GPU-free 2026-11-05): `RENTING_ENABLED`,
`RELEASE_ENABLED`, `ALLOW_UNKNOWN_COUNTRY` and `TREE_KEY_CARRY_OVER` must be exactly `true` or
`false`. `deploy.mjs` refuses any other value, and the Worker refuses one as
`CONFIG_VAR:<name>` on every route. A malformed policy var (any var except the identity vars
`OWNER_GITHUB_ID`, `REPOSITORY`, `REPOSITORY_GITHUB_ID`, `WORKER_URL`, `OIDC_SUB` and the workflow
refs) does not stop teardown: the cron logs `cleanup_config_error` with `teardown: "defaults"`,
closes and cleans up open rentals with the identity vars and the committed defaults, and skips
batch ticks, expiry and the result store until the var is fixed. `/stop-all` still answers 503 in
that state; the cron's deadlines and the reaper end the boxes.

Main Worker cron schedule: `* * * * *`

`preview_urls = false` (supported by the wrangler 4.152.0 schema) keeps version preview hostnames
off. The public origin is `https://ci.kayfabe.dev`; `workers_dev = true` retains the fallback
hostname only while it too is behind hostname-wide Access.

[CODE READ: pinned wrangler 4.152.0, `triggers/deploy.ts` and
`triggers/publish-routes.ts` in its installed CLI] With no configured custom-domain routes,
Wrangler skips `publishCustomDomains` entirely; it does not replace dashboard custom domains.
Keep `routes` absent. The dashboard-attached domain stays coordinator-managed. The public var
changes config, not emitted JavaScript: `deployment.json.bundle_sha256` changes only if the
emitted module changes. See the WK1 domain trace for the local dry-run hashes.

[CODE READ: defaults.json, src/policy.js, src/offers.js, src/index.js] Check policy remains
$1/hour, $6 daily, $30 rolling, $8 reserve, 75-minute boot and a 300-minute hard limit for the
check profile (lane 2, 2026-11-04: Windows required on the master gate; the sweep keeps 180,
`src/tier.js`; deploy the reaper with `REAPER_HARD_MINUTES` 300 first).
MAX_INET_USD_PER_GB defaults to 0.005 in each direction; the offer query, admission and contract
recheck enforce it. DENIED_COUNTRIES defaults to CU, IR, KP, SY, CN, HK, MO, RU, BY (owner update 2026-11-08) and
applies before price and country preference. Besides the ISO alpha-2 code, the alpha-3 code
and the names Vast or a geolocation database may print (CHINA, HONG KONG SAR, MACAO, SYRIAN ARAB
REPUBLIC, "IRAN, ISLAMIC REPUBLIC OF", "KOREA, DEMOCRATIC PEOPLE'S REPUBLIC OF", ...) map to the
code, case-insensitively and on any comma-separated suffix (review V13: a long form is never
UNKNOWN). [CODE READ: src/offers.js; edits3 C] The text is NFKC-normalised (full-width letters
fold), zero-width characters, soft hyphens and the BOM are removed, and full stops, hyphens and
parentheses are ignored for the names ("P.R. China", "Hong-Kong", "Hong Kong (China)", "Korea,
DPR" are denied). Otherwise only Vast's form `region, CC` (two ASCII capitals) gives a code; a
bare code, a look-alike letter (Greek or Cyrillic), a bidi control, lower case or any other
spelling is UNKNOWN.
[CODE READ: src/policy.js; owner ruling 2026-10-24 item 6; edits3 D] Owner-edited blacklists,
all public vars (JSON arrays of positive integers, at most 256 each). Machines (`machine_id`,
reason `MACHINE`): BAD_MACHINE_IDS, when set, replaces the built-in `badMachines` list in
defaults.json, so re-list the defaults you still want; BAD_MACHINE_IDS_EXTRA adds to the
built-in list (or to the BAD_MACHINE_IDS override), so one more machine needs only that var. An
invalid BAD_MACHINE_IDS_EXTRA refuses with `CONFIG_VAR:BAD_MACHINE_IDS_EXTRA`. Hosters:
BAD_HOST_IDS (default `badHosts: []`) rejects every offer whose `host_id` is listed (reason
`BAD_HOST`); an invalid one refuses with `CONFIG_VAR:BAD_HOST_IDS`. To change any of them, edit
the var in the vars file and redeploy with the helper (no owner endpoint exists or is wanted; a
deploy without the var falls back to defaults.json). The Worker's learned `bad-machine:` ledger
entries (frozen KVM boot) stay machine-level.
[CODE READ: src/offers.js, src/index.js, runner.py; owner ruling 2026-10-24 item 9] To find the
ids, read the public log: every `/availability` row (`offers[]`, the cheapest allowed offer per
die, and `rejected_offers[]`, each rejected offer with its reason codes) carries the public Vast
`machine_id` and `host_id`; the runner prints them under *Availability* and puts the rented
box's `Vast machine id` / `Vast host id` in the step summary (status object `machine_id`,
`host_id`, next to the instance `id`). A missing or malformed id shows as null / `-`. No IP,
hostname or offer id is exposed.
ALLOW_UNKNOWN_COUNTRY defaults to false (edits3 C, fail closed): an offer with a missing or
UNKNOWN location is rejected with reason `COUNTRY`; set true to admit it (ranked last).
PREFERRED_COUNTRIES ranks only remaining eligible offers. Contract price failure revokes the
run and attempts deletion; failed deletion retains the liability for cleanup retry.

[CODE READ: src/ledger.js expire, src/index.js sweep; owner ruling 2026-10-24 items 2 and 4] Logs
are relayed (box `/report` -> Worker -> runner `/logs` -> the GitHub Actions log), not kept: the
cron sweep deletes a run's log chunks, log-hash entries and record `LOG_RETENTION_HOURS` (whole
hours, default 6, at most 48; any other value is `CONFIG_VAR:LOG_RETENTION_HOURS`) after its
`ended_at`. Afterwards `/status`, `/logs` and `/stop` for that run answer 404 `NOT_FOUND`. The
spend rows (30-day caps) and the sha-gap rows (kept max(gap, 30 days)) are not log data and stay.
The 4 MiB per-run log cap is unchanged.

[CODE READ: src/index.js, src/ledger.js, src/offers.js, src/policy.js; owner ruling 2026-10-24,
item 8]
Concurrent rentals. The ledger keeps a set of active runs (every run not yet ended, including a
closed run whose destroy is still pending). Public vars, each refused as
`CONFIG_VAR:<name>` unless a whole number 1 to 4:
- `MAX_CONCURRENT_RENTALS` (default 1, `maxConcurrentRentals` in defaults.json): the account cap.
- `MAX_CONCURRENT_CHECK`, `MAX_CONCURRENT_SWEEP` (default: the account cap): optional per-profile
  caps; a value above the account cap is refused, so they can only lower it.

A rent over either cap gets `409 BUSY` (no Vast call); the runner retries BUSY, so at the default
of 1 a second run waits instead of failing at once. [CODE READ: runner.py; edits3 B1; lane 2
2026-11-04: per profile] It stops waiting once its remaining budget (check 330 / sweep 200 minutes
from its start, `WAIT_BUDGET`) is below `ADMISSION_NEED[profile]` (the profile's default hard
limit, 300 / 180 minutes, plus the 5-minute margin, so at most about 25 / 15 minutes of BUSY):
state BUSY, nothing rented. If you raise `HARD_RUNTIME_MINUTES`, the Worker refuses every run
whose budget cannot hold it (`RUNNER_TIME`); the runner constant only bounds the wait.
The daily count, daily and rolling spend caps sum every cost row, the active runs included, and the
credit check (at rent and when a contract is re-priced) requires credit >= `CREDIT_RESERVE_USD` +
this run's worst case + the outstanding worst case of every other active run, so a second box cannot
dodge a cap. The machine of every active run is held from CREATING until the run has ended: its
offers are rejected `IN_USE` in `/availability` and in selection, so two runs never take one machine
(the sweep rotation then moves on to another machine of the die or the next die). Superseding stays
per branch: a newer run (higher GitHub run id) of a branch closes the older runs of that branch as
`SUPERSEDED` and gets BUSY once; a late request of an older run is `NOT_ELIGIBLE` and closes
nothing. One run's failure, close or stop never touches another; `stop-all`, the cron and the reaper
act on every run. To raise the cap, put e.g. `MAX_CONCURRENT_RENTALS=2` in the vars file and
redeploy; check the daily caps first (two worst-case check runs at $1/hour do not fit the $6 daily
cap, see README).

[INFERRED: src/ledger.js transfer-allowance accounting] Per-GB limits reduce exposure but do not
make reserved 15-GB-down/2-GB-up allowances a hard bill ceiling. A hostile box can exceed the
allowance. Keep the owner's main Vast account balance small, monitor it and retain an independent
cleanup backstop.

## Worker and GitHub secrets

[CODE READ: deploy.mjs, wrangler.toml, src/policy.js, runner.py] `WORKER_URL` is a public
Worker var committed as `https://ci.kayfabe.dev`, a bare HTTPS origin without a trailing slash,
path, query, port or user part (the runner accepts no port). It is the exact OIDC audience and
base of the box `KF_BROKER_URL`. GitHub environment `gpu-vast` must have the public **variable**
`VAST_BROKER_URL` with the same origin. Change the runner variable and Worker var together:
a mismatch fails OIDC authentication. An optional vars-file `WORKER_URL=...` entry is uploaded
as a public var and must equal toml; omitting it uses toml. Other origin forms refuse with
`CONFIG_VAR:WORKER_URL`.

Before the **first** deployment using the var, the coordinator must delete the former Worker
secret with the pinned CLI from `ci/vast-broker`:

```sh
wrangler secret delete WORKER_URL
```

A Worker secret and a public var with the same name conflict. Delete the old secret before the
var deployment; `deploy.mjs` prints this prerequisite and never deletes secrets itself. This is
a coordinator migration step, not an instruction for a coding lane to change Cloudflare.

[CODE READ: src/tokens.js, src/routes.js] Set Worker secrets with the pinned CLI (`wrangler secret
put <NAME>`): VAST_API_KEY, RUN_TOKEN_SECRET, OWNER_STOP_TOKEN and BROKER_PATH_PREFIX
(required when renting is enabled). Generate independent values without printing them into logs:

```sh
head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n'
```

[CODE READ: src/tokens.js, src/routes.js, src/index.js] The alphabet is `[A-Za-z0-9_-]`;
signing/owner secrets accept 32-256 characters and the prefix 32-128. Raw padded base64 with `+`,
`/` or `=` refuses. An owner-authenticated availability request reports
CONFIG_SECRET_FORMAT:<name> without the value; other callers receive a generic refusal. Prefix
secrecy reduces scanning noise; OIDC, the run read, live-ledger checks and the per-run
HS256 JWT run token (jose; signed with RUN_TOKEN_SECRET, expires at the hard limit) are the
authentication. Owner-token and prefix comparisons use the platform's `timingSafeEqual`.
A Vast operator can read its KF_* env and callback URL; the box holds only
its own limited capability.

[CODE READ: src/github.js, src/blobs.js, src/index.js] Optional Worker secret GITHUB_API_TOKEN is
the default for GitHub reads (the run read, the box protocol marker and release metadata). Use one
fine-grained read-only token selected only for reindertpelsma/kayfabe and the private store
repositories: Contents, Pull requests, Actions and Metadata read. Authenticated 401/403 reads retry
public metadata without the token. Lifecycle run reads cache for 60 seconds; admission reads stay
fresh. BLOB_GITHUB_TOKEN is an asset-only deprecated fallback. Neither token enters box env,
storage or public responses/logs. Do not put a Worker GitHub token in GitHub Actions.

[CODE READ: src/blobs.js] For blob access, set BLOB_REPO=owner/store and a NONEMPTY
BLOB_ALLOWED_TAG_PREFIXES JSON array such as ["ci-image-"]. Missing/empty prefixes deny all mints.
The Worker returns only an approved short-lived release-asset redirect URL, size and asset name.

### Benchmark copy in R2 (`GET /bench-data/<run>-<attempt>/<name>`)

[CODE READ: src/benchdata.js, src/sigv4.js, src/index.js; owner-approved 2026-10-31; NOT deployed
by the code change: the coordinator deploys after review] A rented box can fetch the licensed
SPECviewperf copy (`docs/DOWNLOADS.md`, "SPECviewperf private copy: handling rules") from the
private R2 bucket `kayfabe-bench-enam` (ENAM, no public access, no custom domain, no `r2.dev`
URL) with its run token and nothing else. The route is a box route: same run token, same
live-run, hard-deadline and provider-running checks as `/blob-url`, no query string. The Worker
answers `302` with `Cache-Control: no-store` to a presigned S3 GET URL (AWS SigV4 query signing,
region `auto`, service `s3`, signed header `host` only) for ONE object. The names are a fixed map
in `src/benchdata.js`; any other name is 404, and nothing lists the bucket:

| Name (box asks) | R2 key |
| --- | --- |
| `specviewperf-15.0.0.tar.zst` | `specviewperf-15.0.0/specviewperf-15.0.0.tar.zst` |
| `specviewperf-15.0.0.CHECKSUMS.txt` | `specviewperf-15.0.0/CHECKSUMS.txt` |
| `specviewperf-15.0.0.SPEC_General_License.pdf` | `specviewperf-15.0.0/SPEC_General_License.pdf` |
| `specviewperf-15.0.0.SPECviewperf-Setup.exe` | `specviewperf-15.0.0/original/SPECviewperf-Setup-15.0.0.exe` |
| `winapps-open.iso` | `winapps-open/kfapps.iso` |
| `winapps-open.manifest.json` | `winapps-open/manifest.json` |

The last two rows are PROPOSED (2026-11-07, Windows apps stage, `docs/design/V3_WINDOWS_APPS_GATE.md`): the app disk of the Windows app matrix, packaged once by a person from
redistributable packages only. They are not deployed and no object exists until the owner uploads it; until then the
stage's answer is RETRY class MEDIA.

Limits (defaults in `defaults.json`): the URL lives at most 1200 s and never past the run's next
deadline (under 30 s left is a 401); at most 4 URLs per object per run, counted in the run
record (the fifth is 429); there is no country gate (owner ruling 2026-11-01: the run token is the gate; a box's country is a
rental preference only).
A presigned URL cannot be revoked, so the run-state check happens before signing and the lifetime
is short. Each mint logs one event `bench_data_url` with `run`, `object` and the expiry
epoch seconds; no URL, key or signature is logged or stored.

Worker secrets (never in `wrangler.toml`, never in GitHub Actions, never in a box):

- `R2_READ_ACCESS_KEY_ID`, `R2_READ_SECRET_ACCESS_KEY`: a READ-ONLY S3 key pair for that one bucket.

Public vars (in the deploy vars file; `deploy.mjs` allows them):

- `R2_ACCOUNT_ID`: the 32-hex Cloudflare account id (the S3 endpoint is
  `https://<R2_ACCOUNT_ID>.r2.cloudflarestorage.com`).
- `R2_BUCKET`: `kayfabe-bench-enam`.

Create the read-only token in the Cloudflare dashboard (Account > API Tokens > Create Custom
Token, or R2 > Manage API tokens > Object Read only): permission group "Workers R2 Storage Bucket
Item Read", resource scoped to the single bucket `kayfabe-bench-enam` (not "all buckets"), no write
group, an expiry you can renew. The S3 pair derives from the token: the Access Key ID is the token
id, the Secret Access Key is the SHA-256 hex digest of the token value. Compute it without
printing the token into a shared log, then store both with the pinned CLI:

```sh
printf %s "$TOKEN_VALUE" | sha256sum | cut -d' ' -f1   # the Secret Access Key
wrangler secret put R2_READ_ACCESS_KEY_ID
wrangler secret put R2_READ_SECRET_ACCESS_KEY
```

The Worker uses no R2 binding and has no write capability to the bucket. The box side is
`scripts/bench/box/fetch_bench_data.sh` (token via `curl --config` on stdin, the 302 target
captured with `-w '%{redirect_url}'` and handed to the download on stdin, so neither the token
nor the presigned URL reaches a command line or a log).

#### Private objects (`GET /bench-data/<run>-<attempt>/private/<prefix>/<path>`, 2026-11-17, NOT deployed)

[CODE READ: src/privatedata.js, src/trust.js, private-objects.json, trust.json] A second namespace of the route above, for the licence-restricted
objects (the proprietary images; private is not sensitive). It needs no new secret or var: it uses the same read-only key pair and `R2_ACCOUNT_ID` /
`R2_BUCKET`. It answers only a run token that carries the `private` scope, decided when the token was issued; a run that was admitted before this
Worker was deployed has a token without the claim and is refused `TRUST_SCOPE_MISSING`. The one new public var, `PROPIMAGES_ENABLED` (exactly `true`
or `false`, default off), makes release legs build and serve their instruction (`GET /instruction/<run>-<attempt>`); leave it unset until the
payload accepts a release leg. The change alters the bundle, and the pin (`deployment.json`, `DEPLOYED_BUNDLE_SHA256`) is NOT regenerated in it: a dry run on the coordinator box did not reproduce the committed pin even for unmodified source, so regenerate it in the reviewed deployment environment before deploying (the deploy helper refuses a mismatch). Details: `docs/design/V3_WORKER_PRIVATE_PRESIGN.md`.

[CODE READ: gpu-vast.yml, gpu-vast-sweep.yml, workflow-guard.js] GitHub environment gpu-vast holds
public variable VAST_BROKER_URL=https://ci.kayfabe.dev, secret VAST_BROKER_PATH, and optional
runner token A secrets (VAST_BROKER_ACCESS_ID and
VAST_BROKER_ACCESS_SECRET), bound only in the sole trusted BASE broker step and passed to the
controller as CF_ACCESS_CLIENT_ID/CF_ACCESS_CLIENT_SECRET. Keep the environment's deployment-branch
policy master-only (review V8); the Worker no longer honours branch copies, so widening it buys
nothing and exposes the environment secrets to branch workflows.
[MEASURED 2026-11-13, review 4 F7; owner ACCEPTED the state] The environment has NO required
reviewer, and its deployment policy allows `v*` tags besides master. Only repo writers (the owner
and the coordinator) can reach it, and an untrusted PR cannot get a run without approval. This is an
accepted risk, not a safeguard (docs/design/V3_SECURITY_MODEL.md section 10).

## Cloudflare Access is dashboard-only

[CODE READ: src/index.js; owner rulings 19:10 and 21:45] Access is a dashboard-only front door:
one hostname-wide policy on `ci.kayfabe.dev` with the same two service tokens below. The
workers.dev fallback may stay enabled only with its own equivalent hostname-wide Access policy.
The admin UI at `https://admin.kayfabe.dev` uses its separate owner-identity Access application. The Worker never
reads or verifies an Access header, JWT or var; Cloudflare checks the token at the edge.

- Runner (token A): GitHub environment secrets `VAST_BROKER_ACCESS_ID` /
  `VAST_BROKER_ACCESS_SECRET`; the runner sends `CF-Access-Client-Id` / `CF-Access-Client-Secret`
  only when both are set.
- Boxes (token B): optional Worker secrets `BOX_ACCESS_ID` / `BOX_ACCESS_SECRET`
  (`wrangler secret put`). Only when both are set, the Worker injects them as
  `KF_ACCESS_ID` / `KF_ACCESS_SECRET` next to the run token; the reporter, `kf-box-kill` and
  `kf-box-blob-url` then send the two headers (box protocol 7). The pair is masked like every
  other Worker secret and is never in a response, log or error body; the payload never sees it.

With the hostname-wide policy live, set the box pair BEFORE enabling renting: without it every
box callback is blocked at the edge and each rental bills until `BOOT_TIMEOUT` and FAILs.

## Vast key scope

[CODE READ: controller-provided scoped permission JSON, src/vast.js] The reviewed console
permission names are:

```json
{
  "misc": ["api.bundles"],
  "user_read": ["api.users.current"],
  "instance_read": ["api.instance", "api.instance.request_logs", "api.instances"],
  "instance_write": ["api.ask", "api.instance"]
}
```

[CODE READ: src/vast.js] This is the permission-name projection, not a credential file. The
console uses api.instance; the documentation spelling api.instance.show is invalid there. No
subaccount is assumed; the Worker is the capability boundary. Create-returned IDs stay owned even
when their label changes (fixed OWNERSHIP_MISMATCH event).

## V2 acceptance check (contract recheck)

[CODE READ: src/index.js checkContract, src/policy.js offerPrice; review V2] Behaviour is
unchanged in this round. At create and on every update the Worker re-applies the offer price rule
to the instance row and destroys the box when a field is missing or `dph_total` differs from
`dph_base + storage_cost*120/720` by more than 1e-6 relative. That is money-safe but would make CI
dead if real instance rows differ from offers. INFERRED: no recorded real instance row carries all
five fields. Acceptance check at the first watched rental: read that instance once, read-only, and
confirm `dph_base`, `dph_total`, `storage_cost`, `inet_up_cost` and `inet_down_cost` are present
and consistent. If not, stop with `stop-all` and decide on this proposal (not implemented):
destroy only on a positively higher parsed price; when instance fields are missing or
inconsistent, keep the admitted offer price and log a fixed event.

## Independent reaper

[CODE READ: ../vast-reaper/worker.js, ../vast-reaper/wrangler.toml] Deploy the separate
ci/vast-reaper Worker with its OWN cron and secret REAPER_VAST_API_KEY, never the main broker key.
Its key needs list and delete only: `instance_read: ["api.instances"]` (the list
`GET /api/v1/instances/`) and `instance_write: ["api.instance"]` (`DELETE
/api/v0/instances/<id>/`); no `api.ask`, `api.bundles` or user permission (INFERRED from the
console permission names; a leaked reaper key can delete instances but cannot rent). Keep the
reaper's `REAPER_HARD_MINUTES` (300 since 2026-11-04, was 180) at or above the main Worker's `HARD_RUNTIME_MINUTES`; raise
the reaper first, or it deletes live CI boxes. It has no public controls, rental
path, broker imports or LEDGER binding, and takes no main-Worker var. Deploy first, then put the
secret (a `secret put` before the first deploy would prompt to create the Worker):

```sh
cd ci/vast-reaper
../vast-broker/node_modules/.bin/wrangler deploy --dry-run
../vast-broker/node_modules/.bin/wrangler deploy
../vast-broker/node_modules/.bin/wrangler secret put REAPER_VAST_API_KEY
```

Reaper cron schedule: `*/5 * * * *`

[INFERRED: workers_dev=false and no routes] Confirm the deploy output lists that schedule; the
reaper has no other trigger. Until the secret is set each tick logs `reaper_unavailable` and
deletes nothing.

[CODE READ: ../vast-reaper/worker.js] Default hard=300 minutes (2026-11-13: the code default was 180,
below the main Worker's hard limit), margin=15. It deletes only
strictly older exact kf-ci-<run>-<attempt> labels with a valid numeric provider start_date, after
matching ID/label/start_date in two list snapshots; anything uncertain fails closed. Each sweep
deletes at most 20 and confirms absence. A failed DELETE no longer aborts the sweep (V9): the
remaining boxes are still deleted, the report counts `{deleted, unconfirmed, failed}` and the next
tick retries. A failed list still aborts the whole sweep. Logs carry fixed event/count fields and a static
`reason` on `reaper_unavailable`: `configuration` (local admission), `transport` (fetch/body read),
`http_refusal` (non-200 or redirected response), `invalid_response` (missing or oversized body),
`invalid_json` (UTF-8/JSON decoding), `incomplete_list` (success/shape/pagination/row-cap check),
or `malformed_list` (null document or invalid/duplicate ID). These name the failed check, not a
provider root cause. No exception text, provider body, key, header, label, ID or URL is reported.

**NOT APPLIED, 2026-11-24:** the reaper's optional `REAPER_SEEN` KV binding (the memory of ids seen under a
`kf-ci-` label, so that a relabelled box is still reaped) is commented out in `ci/vast-reaper/wrangler.toml`,
so the reaper decides by label alone. The steps are in "Worker hardening", "Owner checklist" (steps 1 and 2).

[INFERRED: independent scheduler and account quotas] Put the reaper in a separate Cloudflare
account if request-quota independence is required. Provider outages and inaccurate
start_date/labels can still prevent deletion. Keep the prepaid balance small.

## Release gate

[CODE READ: release_gate.py, release-qemu.yml; final review W4] `release-qemu.yml` (owner
dispatch on master) runs `release_gate.py`, which accepts only when the latest `gpu-vast` commit
status of that exact master sha is `success` from `github-actions[bot]` with description
`GPU broker GRACE` or `GPU broker NONE` (a GPU result), and its run is a completed, successful
`gpu-vast.yml` `push` run on `master` with that `head_sha`. Dispatch, `pull_request_target`,
other branches and a path-policy `NOT_NEEDED` status refuse, so a docs-only master commit cannot
be released on its own. TODO (owner): the planned tag-only release CI will replace this
dispatch workflow; the gate then needs its trigger rule restated.
Tentative, RC1, 2026-11-25, pending the owner's ruling on decision A5 (option B: retire release-build.yml when release-qemu.yml is on master). `release-build.yml` (the pre-v3 provenance workflow) is retired by that change; this gate is shared and stays.

## Tiers and the release run (wtier, 2026-11-05)

CODE READ (`src/tier.js`, `src/policy.js`, `src/release.js`, `deploy.mjs`, branch
`claude/worker-tier-20261105`); nothing here was deployed or run against Vast. How to plan and
start a release: [README](README.md), "Tiers, the admin start and the release run".

What changes on deploy without any new var: a master PR (middle tier) rotates its die across the
four families instead of taking the cheapest `CHECK_DIES` class; boxes carry `KF_TIER`; the admin
page gains Plan and Start (small and middle starts work at once; a large Start is refused until
`RELEASE_ENABLED=true`); the cron advances batches; the account-wide daily cap
`ACCOUNT_DAILY_USD` (default 50) bounds check, sweep and release spend together.

Vars for running a release (public, in the vars file outside the checkout; `deploy.mjs` accepts
them): `RELEASE_ENABLED=true` (the kill switch; default false), `MAX_CONCURRENT_RENTALS=9` together
with `MAX_CONCURRENT_CHECK=1` and `MAX_CONCURRENT_SWEEP=1` (raising the account cap alone also raises
check and sweep). A release gets at most the account cap minus 1 boxes (`MAX_CONCURRENT_RELEASE`,
default exactly that, at most 8), so one slot always stays free for the master gate; with the
committed account cap of 1 the plan says `NO_SLOTS`. Optional: `RELEASE_COST_CAP_USD` (default 40,
at most `RELEASE_DAILY_USD`), `RELEASE_MAX_PRICE_USD_HOUR` (2), `RELEASE_DAILY_USD` (40),
`RELEASE_DAILY_RENTALS` (24), `RELEASE_HARD_RUNTIME_MINUTES` (300, may only be lowered),
`RELEASE_RERUNS_PER_LEG` (1, 0 to 2), `RELEASE_STAGES` (`[]`; `["specviewperf"]` only once the lane
plan below exists: the lane exists since 2026-11-07 as a DRAFT, `docs/design/V3_SPEC_GATE.md`, and a box that gets the slot without
`KF_SPEC` refuses it before any stage), `RELEASE_DIES`, `MIDDLE_ROTATION` (JSON family lists, no spaces),
`MIDDLE_VRAM_FLOOR_MB` (0 = off; TBD from the trio footprints) and `ACCOUNT_DAILY_USD`. The shared
`ROLLING_SPEND_USD` (default 30) also bounds a release: the offline plan of the synthetic market
estimates 18.63 USD from SYNTHETIC prices, so a release in a month with other spend needs it raised.
INFERRED (admin README storage note): 8 concurrent boxes write 8 log streams into the same Durable
Object; keep `LOG_RETENTION_HOURS=6` and check storage after the first release.

Money bounds (CODE READ): every release box is admitted only while the release's spend (settled
legs at cost, open legs at their reserved liability) plus its own worst case stays under the cost
cap, and its contract price as the provider reports it is re-checked against the same cap (a box above it is closed
as `CONTRACT_BUDGET`). A release leg reserves its hard limit plus one cron period (301 minutes); the
independent reaper deletes a box only after 300 + 15 minutes plus up to one 5-minute reaper tick, so
a box whose teardown failed can bill about 19 minutes beyond its reservation (INFERRED: about 5 USD
for 8 boxes at the 2 USD/hour cap). Turning `RENTING_ENABLED` or `RELEASE_ENABLED` off stops every
running release at the next cron tick: `admit()` refuses, so no pending leg or re-run is rented
(those legs end MISSING); boxes already running finish to their result or deadline unless stopped.

Time budget of one box (300 minutes): the trio agent reported on 2026-11-05 (relayed by the
coordinator; its run and revision are in that agent's report, not re-checked here) a Windows gate
of 968 s warm on an RTX 4090 and 89.5 minutes for the whole Worker check run. INFERRED: a second Windows run on the same box
(`KF_WINDOWS_RUNS=2`, image reused) adds one more gate, about 16 minutes warm, so about 106 minutes in
all. The slowest gate recorded on 2026-11-04 (AD104, 5065 s, traces/die_coverage_20261104/) would
give about 3 hours, still inside 300; the payload refuses a second run with less than 45 minutes left
(`windows_retry_time`, a RETRY, never a pass).

Rollback (CODE READ, review F4): release records and spend rows are stored with `profile: 'check'`
plus `budgetClass: 'release'`, so an older Worker can read, count and prune them: it counts release
spend under the check profile's daily cap (conservative; it can refuse check rentals until the UTC
day ends) and prunes rows after 30 days like any other. An older Worker ignores `batch:` rows, so no
new release leg starts; for an open release box its cron asks GitHub for the box's run (a batch id,
not a GitHub run), which is absent, so it closes the box as `RUN_GONE` (INFERRED from the predecessor's
`update()`). Procedure: set `RELEASE_ENABLED=false` (redeploy vars) first, then press Stop all (or
`POST /stop-all` with the owner token), confirm in the Vast console that no `kf-ci-8...` box remains
(the reaper also ends any box older than 315 minutes), and only then deploy the older bundle.
Correction to the first version of this section (2026-11-05): it said the old Worker recovers once
release rows age out after 30 days; that was wrong (it refused before reaching its prune line and
never recovered). That row shape no longer exists.

Commit gap (review F6): release legs do not write the one-rental-per-commit marker, so a release of
a commit never refuses that commit's own master gate with `BUDGET:sha-gap`.

`/bench-data` scope (unchanged, noted by review F10): any live box can ask for a presigned
SPECviewperf URL; restricting it to boxes whose run lists the `specviewperf` stage is left for the
SPECviewperf lane.

SPECviewperf stage, PROPOSED 2026-11-07 (`docs/design/V3_SPEC_GATE.md`; nothing here is deployed and nothing changes today): the box
runs one lane per box, `KF_SPEC=lanea|laneb|both`, with `KF_STAGES=specviewperf` (large tier only). `src/tier.js` can send `KF_SPEC`
(`tierEnvironment(profile, {stages, spec})`, tested) but no caller does. To turn the stage on the owner decides: (1) which leg of a die
sends which lane (proposal: the first of two machines `lanea`, the second `laneb`; a die with one machine needs a second rental for
lane B); (2) a release verdict that needs BOTH lane rows (`specviewperf_lanea`, `specviewperf_laneb`) before it counts the stage as
passed, because `releaseVerdict` today counts the stage on one PASS; (3) the disk request for release legs: a lane needs about 130 GB
free and the whole tree 190 GB, and the Worker asks for 120 GB (`diskGb`, `src/vast.js`); the native run requested 300 GB with a
220 GB floor. The run report drops every string that names the benchmark (`runreport.js`), so the stage's rows reach the report as
`spec_viewsets*`.

The reaper limit does not change: the release hard limit is at most 300 minutes, equal to
`REAPER_HARD_MINUTES`, so no reaper deploy is needed first.

Coordinator order (after the PR is merged AND master carries the new `deployment.json` pin, because
master's runner validates the deployed bundle hash):

```sh
cd /path/to/checkout && git checkout <master commit that carries the pin>
npm ci --prefix ci/vast-broker --ignore-scripts --no-audit --no-fund
npm ci --prefix ci/vast-admin --ignore-scripts --no-audit --no-fund
node --test ci/vast-broker/test
node --test ci/vast-admin/test/*.test.mjs
node ci/vast-broker/scripts/mutate-tiers.mjs
# 1. (no reaper change) 2. the broker, with the release vars if a release is planned:
node ci/vast-broker/deploy.mjs /path/outside/checkout/broker.vars --dry-run
node ci/vast-broker/deploy.mjs /path/outside/checkout/broker.vars
# 3. the admin Worker (same Access vars as before; see ../vast-admin/README.md):
ci/vast-broker/node_modules/.bin/wrangler deploy --config ci/vast-admin/wrangler.toml --dry-run
ci/vast-broker/node_modules/.bin/wrangler deploy --config ci/vast-admin/wrangler.toml
```

Acceptance without renting: on the admin page press Plan for a master commit with tier `large`; the
answer lists the planned dies and the estimate and `renting: false`, and the Vast account shows no
new instance. The first Start is a watched run (budget decided by the owner).

## First watched rental (checklist)

### Current checklist — correction 2026-10-25

[CODE READ: master `a9105acb6`, `scripts/ci/vast_payload.sh`, `scripts/ci/vast_payload.py`,
`scripts/ci/vast_report.py`, `scripts/ci/vast_onstart.sh`] The payload is present on master.
`payload_missing` remains a fail-closed fallback for a tested checkout without the shell entry
point; it is not the expected result for current master. This checklist supersedes the older
checklist retained below. These are owner/controller acceptance instructions, not a record of
deployment, secret configuration or a successful hosted run.

1. Keep `RENTING_ENABLED=false`. Use only reviewed master code and the deploy helper's
   `deployment.json` bundle-hash check for the initial deployment. Branch work is not deployment
   authority; the owner/controller must accept and merge any required changes first.
2. Require GitHub environment `gpu-vast` to allow **master only**; a required reviewer is
   optional at the owner's discretion.
   Check its deployment-branch policy read-only with
   `gh api repos/<repo>/environments/gpu-vast`; branch workflows must not bind its secrets.
3. Review the scoped main Vast key against [Vast key scope](#vast-key-scope), and configure the
   Worker secrets listed [above](#worker-and-github-secrets). Set the public WORKER_URL var and
   GitHub environment VAST_BROKER_URL variable to the same origin; the coordinator deletes the
   old WORKER_URL secret before the first var deploy, as documented above.
   With hostname-wide Access, require both runner token A secrets and both box token B secrets
   before renting; see [Cloudflare Access](#cloudflare-access-is-dashboard-only). Keep the two
   tokens distinct and credentials out of logs and payloads.
4. Deploy the [independent reaper](#independent-reaper) with its separate list+delete key,
   compatible hard limit and `*/5 * * * *` schedule. Before renting, observe an application
   `reaper_complete` event with `deleted: 0` on a successful, complete provider list with no
   overdue matching instances. Do not create an overdue instance to test deletion. Cron
   invocation outcome `ok` alone is insufficient: `worker.js` catches failures and emits
   `reaper_unavailable`, which leaves this gate unmet. A no-delete observation establishes the
   list path only; live deletion remains untested.
5. Obtain owner acceptance of [ledger placement](docs/PLACEMENT.md)
   before enabling admission. Master `src/index.js` still addresses
   `owner-shared-vast-account` without a location hint. The new `owner-shared-vast-account-enam-v1` identity
   with an `enam` hint is branch-only [PR #123](https://github.com/reindertpelsma/kayfabe/pull/123), not live.
   Review the old ledger's active runs, pending cleanup and retained spend/commit rows while
   renting is off; do not assume the placement proposal's historical “no rentals yet” premise
   still holds. A new name does not move those rows. Resolve liabilities and preserve cap/gap
   accounting, or require an explicit migration decision, before switching identities; retain
   the namespace and migration history.
6. Set **`DAILY_RENTALS=1` and `MAX_CONCURRENT_RENTALS=1`** explicitly in the vars file
   (optionally lower `MAX_PRICE_USD_HOUR`) and deploy with renting still off. Pause agent and
   owner pushes, PR updates and merges that use the owner's credentials throughout the watch:
   eligible owner-triggered events can authorize another rental.
7. Have `stop-all` ready with the owner stop token and an Access service token for the whole
   hostname. The owner/controller must watch the single rental and be able to stop it.
8. Only after all gates above, the owner/controller sets `RENTING_ENABLED=true` through the
   reviewed deploy path and triggers **exactly one** run. Check OIDC admission, box Access
   callbacks, progress/heartbeats and the structured result/log delivery.
9. During that rental, read its exact instance row once, read-only, and inspect the V2 fields
   `dph_base`, `dph_total`, `storage_cost`, `inet_up_cost` and `inet_down_cost` for presence and
   consistency; see [V2 acceptance check](#v2-acceptance-check-contract-recheck). If inconsistent
   or missing, use `stop-all` and obtain the owner's decision; no pricing-policy relaxation is
   implied.
10. Inspect the actual payload suite rows and failure diagnostics, rather than presuming PASS
    or `FAIL(payload_missing)`. The runner attempts immediate stop after the final log fetch;
    grace, main cron and reaper remain fallbacks. On failure or unavailable reporting, use the
    ready stop path and reconcile cleanup.
11. After the watch, set `RENTING_ENABLED=false` again through the reviewed deploy path and
    confirm the exact rented instance ID is absent at the provider and its ledger cost row is
    settled. A result or stop acknowledgement alone is insufficient. Keep renting off pending
    owner acceptance of the outcome and any further rollout. Resume paused activity only once
    renting is off and cleanup is reconciled; retain the one-rental caps until the owner
    explicitly approves changing them.

### Superseded checklist — retained history

[SUPERSEDED 2026-10-25 by the current checklist above: the unverified reaper-schedule-only
gate, implicit placement assumption, automatic cap restoration and expected
`payload_missing` outcome below are not current acceptance instructions.]

[CODE READ: final review 2026-10-23 section 8 (c); owner rulings 2026-10-24] Before the first
rental with `RENTING_ENABLED=true`, in this order:

1. This branch is merged to master and deployed with renting off; the deploy helper printed the
   bundle hash in `deployment.json`.
2. GitHub environment `gpu-vast`: set the deployment-branch policy to `master` only (review W1:
   today any branch workflow can bind it) and, if wanted, a required reviewer. Check with a
   read-only `gh api repos/<repo>/environments/gpu-vast`.
3. Public vars: WORKER_URL=https://ci.kayfabe.dev in toml and the same GitHub environment
   VAST_BROKER_URL variable. The coordinator runs `wrangler secret delete WORKER_URL` before
   the first var deploy. Worker secrets: VAST_API_KEY with the scoped permission JSON below, BOX_ACCESS_ID / BOX_ACCESS_SECRET (token B; without them the
   hostname-wide Access policy blocks every box callback and the box bills until BOOT_TIMEOUT).
4. The reaper is deployed with its own list+delete key (see *Independent reaper*) and its deploy
   output lists `*/5 * * * *`.
5. Only one trigger may rent during the watch: keep `MAX_CONCURRENT_RENTALS` at its default 1,
   put `DAILY_RENTALS=1` (and optionally a lower
   `MAX_PRICE_USD_HOUR`) in the vars file and redeploy, and pause agent pushes, PR updates and
   merges that use the owner's credentials (every owner-credential `pull_request_target` or
   master push is owner-triggered and rents). Resume them, and restore `DAILY_RENTALS`, after
   the watch.
6. Keep `stop-all` ready: the owner stop token plus an Access service token (Access covers the
   whole hostname).
7. Set `RENTING_ENABLED=true` in the vars file and redeploy; trigger exactly one run.
8. During the rental, read its instance row once, read-only, and check the V2 price fields
   (`dph_base`, `dph_total`, `storage_cost`, `inet_up_cost`, `inet_down_cost` present and
   consistent; see *V2 acceptance check*). If not, `stop-all` and decide.
9. Expect `FAIL(payload_missing)` while `scripts/ci/vast_payload.sh` is absent (F14). After the
   result the runner stops the box at once; confirm the instance is gone and the cost row
   settled, then set `RENTING_ENABLED=false` again until the payload lands.

## Rollout

[CODE READ: docs/BOX_PROTOCOL.md, src/github.js, scripts/ci/vast_report.py] Box protocol is 7.
Before any Vast call the Worker reads `scripts/ci/vast_report.py` at the exact tested sha and
refuses `NOT_ELIGIBLE` unless it contains the line `BOX_PROTOCOL = "7"` (V6), so commits from
before this round cannot burn a boot window. Earlier (v1/v2) run capabilities are rejected: run
tokens are HS256 JWTs since protocol 7. Disable admission and drain existing rentals before
upgrading, and keep the ledger namespace.

[CODE READ: master `a9105acb6`, `scripts/ci/vast_payload.sh`, `scripts/ci/vast_payload.py`,
`scripts/ci/vast_report.py`] Correction 2026-10-25: the shell entry point restores setup assets,
then executes the Python payload at the tested checkout. The payload checks disk/KVM readiness
and the approved SHA, then runs provision, native CUDA ladder, merge bar and guest CUDA ladder
under the soft deadline and host-Xid guards. It persists suite counts and hardware, retaining
completed rows when a later stage fails. The reporter binds SHA, nonce and runner nonce and
refuses PASS for missing/invalid results, timeouts, failed/skipped/empty suite rows or unknown
hardware; exit status and log text cannot supply PASS. These are source contracts, not hosted
or hardware acceptance evidence.

Follow the [current checklist](#current-checklist--correction-2026-10-25): renting-off deployment,
master-only environment, scoped keys and both Access pairs, successful reaper list/no-delete
observation, owner placement acceptance with old-ledger accounting review, stop readiness, one
watched rental with both one-rental caps, V2 inspection and exact-ID absence/cost settlement.
Keep renting off afterward. The placement change in PR #123 requires owner review and merge
before deployment; preserving the namespace alone does not transfer state to a new object name.

[SUPERSEDED 2026-10-25: the paragraph below predates the payload on master. Schedule confirmation
alone does not establish the reaper list path; use the application event gate above. No hosted,
provider or hardware success follows from mocks or source inspection.]
[INFERRED: unexercised infrastructure] Deploy with renting off first, deploy the reaper and confirm
its schedule, verify owner stop and bundle metadata, then do hosted acceptance: OIDC claims, the
V2 instance-row check, the box Access pair (set before renting) and one watched rental. The payload
script `scripts/ci/vast_payload.sh` is still absent (F14), so a real rental today posts
`payload_missing` and FAILs. Mocks prove no hosted, provider or hardware behaviour.

## Same-tree gate reuse

CODE READ 2026-10-27 (`gate_reuse.py`, `release_gate.py`): master pushes may reuse a direct original hardware PASS from an identical parent/associated-PR tree, with GitHub Actions creator and CI/run checks. The existing named GPU job replays bounded original result lines and summary; missing evidence uses the existing gate. Release validation independently rechecks the original metadata. This is a workflow-only change with no Worker deployment. See [operator guidance](../../docs/howto/ops/gpu-gate-reuse.md).

## Result store (D1)

[CODE READ 2026-11-05: wrangler.toml, src/ingest.js, src/results.js,
ci/platform-api/migrations] NOT DEPLOYED. What the CI Worker needs for the result store and
`POST /v1/requirements/check` ([README](README.md), "Result store"):

| Name | Kind | Where | Notes |
|---|---|---|---|
| `DB` | D1 binding | `wrangler.toml` (committed) | database `kayfabe-platform`, id `c6292be2-742d-4a05-95fd-749705ab30bc` (not a secret), shared with `ci/platform-api` |
| `ROW_TAG_KEY` | Worker secret | `wrangler secret put` | random base64url, 32-512 characters; HMAC key of result rows; never on a box, never in GitHub |
| `GITHUB_API_TOKEN` | Worker secret (existing, optional) | unchanged | the tree key reads the git data API; INFERRED from GitHub's documented limits: unauthenticated reads are limited to 60 per hour, and one tree key costs 2 requests (commit, root tree), 1 for a `.workerignore`, and 1 per top-level directory that is not wholly ignored: 15 for this repository with the default list (16 top-level directories in `git ls-tree` of `d74f6063d`, 3 ignored) |
| `TREE_KEY_CARRY_OVER` | public var (optional) | vars file (`deploy.mjs` allows `true`/`false`) | default off: requirements count only the same commit's rows. Set `true` only after boxes delete ignored files after cloning (review of #258, H2) |

Without `DB` or `ROW_TAG_KEY` the Worker behaves as before: nothing is queued, nothing is written,
and the check answers 503 `STORE_UNAVAILABLE`.

Order (coordinator only; a coding lane never runs these):

1. Merge the PR to `next`, then the `next` -> master batch. Master's `runner.py` pins the deployed
   bundle, so the Worker is deployed only after master carries the new `deployment.json` hash.
2. Apply the migrations from the public API's directory (the only migrations directory; the
   broker's `migrations_dir` points to the same files):
   ```sh
   cd ci/platform-api
   npx wrangler d1 migrations list kayfabe-platform --remote
   npx wrangler d1 migrations apply kayfabe-platform --remote
   ```
   `list` shows whether `0001_init.sql` was applied already; `apply` applies what is missing
   (`0002_ci_results.sql` and `0003_ci_run_claims.sql` only add tables and indexes; 0003 holds the
   setup picker's claimed host facts). Apply 0003 before deploying the Worker bundle that writes it. A
   Worker deployed first still stores every run (claims are written in a second batch after the run's
   row, and a failure there is logged, never fatal) and logs one line per run,
   `CLAIMS_FAILED ... table ci_run_claims is missing; apply ci/platform-api migration 0003`, until the
   table exists; those runs then have no claims (their rows are not rewritten).
   **Run `list` before `apply`:**
   `0002_ci_results.sql` was edited during review (the `tree_kind` CHECK gained `claimed`), which is
   safe only because it has never been applied anywhere. If `list` reports 0002 as already applied
   to the remote database, stop: the remote table has the old CHECK, and the fix is a new migration,
   not a re-apply.
3. Create the row-tag key without printing it, and store it as a Worker secret:
   ```sh
   cd ci/vast-broker
   openssl rand -base64 48 | tr '+/' '-_' | tr -d '=\n' | npx wrangler secret put ROW_TAG_KEY
   ```
   Keep no other copy: losing it only means existing rows stop counting for gates (open question
   6 of the design: rotation).
4. Deploy the CI Worker as above (`node ci/vast-broker/deploy.mjs <vars-file> --dry-run`, then
   without `--dry-run`); the helper refuses unless the bundle hashes to `deployment.json`.
5. Deploy the public API (`cd ci/platform-api && npx wrangler deploy`); it needs no secret.
6. Check: `npx wrangler d1 execute kayfabe-platform --remote --command "SELECT COUNT(*) AS n FROM ci_runs"`
   from `ci/platform-api` (0 before the first rental), and `GET https://api.kayfabe.dev/v1/ci/trees`
   (an empty list before the first rental).

Rollback: deleting the `ROW_TAG_KEY` secret (`npx wrangler secret delete ROW_TAG_KEY`) stops all
queueing and writes on the next request; the tables can stay.

## Evidence bucket (failed-run bundles)

[CODE READ 2026-11-06: wrangler.toml, src/evidence.js, src/index.js, scripts/ci/vast_evidence.py,
scripts/ci/fetch_evidence.py; GPU-free node and python tests only. NOT DEPLOYED. No real R2 bucket,
no real Worker and no box has run any of it.] A rented box is destroyed after its grace period and
the runner shows a bounded part of the log, so a failed run used to lose its evidence. At the end
of every run (pass or fail) the box builds one bounded, scrubbed bundle (the gate and provision
evidence, host dmesg, `free`/`df`/`ps`/`nvidia-smi -q` header, log tails and the newest
screenshots; what it holds and what it drops first is in
[scripts/ci/VAST_PAYLOAD.md](../../scripts/ci/VAST_PAYLOAD.md), "Evidence bundle") and uploads it
once to `POST /evidence/<run>-<attempt>` with its run token ([box protocol](docs/BOX_PROTOCOL.md),
"Evidence upload"). The Worker stores it through an R2 WRITE binding in a PRIVATE bucket. Nothing in
the public API, the status object, the runner display or the site links to it, and no Worker route
lists or serves it: only the coordinator reads it.

| Name | Kind | Where | Notes |
|---|---|---|---|
| `EVIDENCE_BUCKET` | R2 binding | `wrangler.toml` (committed, `[[r2_buckets]]`) | bucket `kayfabe-ci-evidence`; write-only use (`put`, and `head` to refuse an overwrite) |
| (none) | secret / var | | the binding needs no secret and no var; `deploy.mjs` is unchanged |

Object keys: `<profile>/<run id>/<attempt>.tgz` (the bundle, `Content-Type: application/gzip`) and
`<profile>/<run id>/<attempt>.json`; the replacement rental after a provider fault reuses the run key,
so its objects are `<attempt>-r1.tgz` and `<attempt>-r1.json` and the faulted box's bundle is kept (a small manifest: sha256, size, upload time, the sections the
box said it kept and dropped, the scrub counts, `scan: clean`, and the rental's tier, family, die,
batch and verdict as the Worker knows them). `profile` is `check`, `sweep` or `release`. One
rental is one leg: a release or admin leg is an ordinary rental with its own run key, so the key
already names run, attempt and leg. A second upload for the same rental is `409 EVIDENCE_EXISTS`
(the queue's own `409 BUSY` is a different answer: retry). The cap is 8 MiB of compressed bundle,
enforced from the declared `Content-Length` before the body is read (`411` without one, `413` above
it).

Where the bytes go (review of PR #274, finding F1): the 8 MiB body is read, checked and written to
the bucket by the stateless gateway Worker; it never enters the one ledger Durable Object, whose
128 MB isolate also serves `/report`, `/rent` and the cron. The gateway asks the ledger for a few
bytes of reservation (`https://internal.invalid/evidence/reserve`: authenticates the run token against
the record, checks the rental is live, sets the PENDING flag, answers the object keys), writes the
bucket, and tells the ledger the outcome (`/evidence/settle`: STORED, EXISTS or FAILED; FAILED clears
the flag so the box can retry). Bounds: at most 2 bodies held per gateway isolate and at most 4
reservations open across the whole ledger (the rest get `503 EVIDENCE_BUSY`, which the box retries),
at most 6 uploads a minute per rental at the gateway, and a PENDING flag older than a minute no
longer blocks.

Order (coordinator only; a coding lane never runs these):

1. Merge the PR to `next`, then the `next` -> master batch. Master's `runner.py` pins the deployed
   bundle, so the Worker is deployed only after master carries the new `deployment.json` hash.
2. Create the bucket BEFORE the deploy, then the lifecycle rule (step 3), then deploy. CODE READ of
   `node_modules/wrangler/wrangler-dist/cli.js` (4.152.0; review of PR #274, finding F9): a plain
   `wrangler deploy` whose config names a bucket that does not exist CREATES it (`provisionBindings`;
   the hidden flags `--experimental-provision` / `--x-provision` and `--experimental-auto-create`
   both default to true), with no location hint and no lifecycle rule, so its objects would never
   expire. `deploy.mjs` therefore passes `--x-provision=false` (the flag is accepted by `wrangler
   deploy --dry-run`; run 2026-11-06, bundle unchanged): with it a missing bucket fails the deploy
   instead of being created. Do not deploy this Worker with a bare `wrangler deploy`. Placement hint
   `enam` (the ledger's Durable Object is placed in ENAM); no public access, no custom domain, no
   `r2.dev` URL:
   ```sh
   cd ci/vast-broker
   npx wrangler r2 bucket create kayfabe-ci-evidence --location enam
   ```
3. Set the retention rule, 30 days from upload, every key:
   ```sh
   npx wrangler r2 bucket lifecycle add kayfabe-ci-evidence expire-evidence-30d "" --expire-days 30 -y
   npx wrangler r2 bucket lifecycle list kayfabe-ci-evidence
   ```
   The argument order (`<bucket> [name] [prefix]`, `--expire-days`) is from `wrangler r2 bucket
   lifecycle add --help` of the pinned wrangler 4.152.0 (read 2026-11-06, not run; `-y` skips its
   confirmation prompt). The rule is the only retention: the Worker never deletes an object.
4. Deploy the CI Worker as above (`node ci/vast-broker/deploy.mjs <vars-file> --dry-run`, then
   without `--dry-run`). The binding comes from the committed `wrangler.toml`; the helper still
   refuses unless the bundle hashes to `deployment.json`.
5. Check without a rental: `POST /evidence/<any run>` with a bad token answers `401` from a
   deployed Worker (the same answer as without the binding; a live token is needed to see
   `404 EVIDENCE_DISABLED` or `200`). The first real check is the first failed gate run after the
   deploy: the box log ends with `evidence uploaded: <run>/<attempt> <bytes> sha256 <12 hex>`, and
   `python3 scripts/ci/fetch_evidence.py list --run <run>` shows the keys.

To read a bundle, with the coordinator's own credentials (never a box's, never GitHub's):

```sh
# one known key, with the Cloudflare login wrangler already has:
npx wrangler r2 object get kayfabe-ci-evidence/check/42111518119/2.tgz --file ev.tgz --remote
# listing and verified download (S3 key pair of an Object Read token on this bucket, in the environment):
CF_ACCOUNT_ID=... R2_ACCESS_KEY_ID=... R2_SECRET_ACCESS_KEY=... \
  python3 scripts/ci/fetch_evidence.py list --run 42111518119
python3 scripts/ci/fetch_evidence.py get 42111518119-2 --out /data/evidence/42111518119-2
python3 scripts/ci/fetch_evidence.py members /data/evidence/42111518119-2/42111518119-2.tgz
```

(`wrangler r2 object get` takes `{bucket}/{key}` and `--file`/`--remote`; read from `--help` of the
pinned wrangler, not run.) A bundle is DATA from a box that ran untrusted code: read it, never run
anything from it, extract only into an empty scratch directory.

Without the binding (never created, or the block removed), the route answers `404 EVIDENCE_DISABLED`
to an authenticated box; the box prints one `KF_EVIDENCE_SKIPPED reason=upload_http_404` line and
carries on. An old Worker answers 404 for the unknown route, and an old box never calls it, so both
directions keep working. Rollback: remove the `[[r2_buckets]]` block and redeploy (or delete the
bucket after removing the binding); nothing else depends on it.

INFERRED, not measured (what a first real run must confirm): that the R2 binding's `put` accepts a
`Uint8Array` body with `customMetadata`, and that `head` returns `null` for a missing key; that a
Worker request body of 8 MiB is delivered in full to the gateway Worker; the memory of a gateway
isolate holding two such bodies (two copies each while they are joined, about 32 MiB); and that the
lifecycle rule applies to keys written by the binding. The local tests use a fake bucket and call the
ledger service in-process, not a Durable Object.


## Public logs and run reports (full logs, structured reports, host sessions)

STATUS: DESIGN-ONLY as a deployment, 2026-11-07. [CODE READ: wrangler.toml, src/publiclog.js,
src/runreport.js, src/publish.js, src/index.js, src/ledger.js, ci/platform-api/migrations/0004;
GPU-free node, python and mutation tests only.] No real R2 bucket, no real D1 database, no Worker
and no box has run any of it. Contract: `/root/night/REPORT_CONTRACT.md` (coordinator, 2026-11-07).

What it does. When a run is settled (any reason: result, timeout, stop, provider fault), the cron
publishes, OFF the serialized teardown queue and with bounded waits, two objects to the PUBLIC R2
bucket `kayfabe-logs-public` (served at `https://logs.kayfabe.dev`): `<run id>/log.txt` (the whole
log, secrets redacted, and nothing else changed but one prefix on forged lines; see the bounds below) and `<run id>/report.json` (the
box's structured report, bounded and re-validated by the Worker, with the Worker's own identity
fields). The run id is `vast-<github run>-<attempt>-<leg>`. The same report goes to D1 (`ci_run_reports`,
`ci_subruns`, `ci_run_tests`, `ci_run_perf`, `ci_run_apps`, migration 0004). The public API serves it
([ci/platform-api/README.md](../platform-api/README.md)). The verdict, the teardown and the budget never
depend on any of it: the publisher runs after the sweep, a failure is one log line (fixed word, never
a message). An entry that cannot finish backs off (1, 2, 4 minutes, then 5) so that a few stuck runs never keep the others from being published; it is tried at most 60 times (about 4.5 hours, inside the 6 hours the pieces are kept), then dropped.

| Name | Kind | Where | Notes |
|---|---|---|---|
| `LOGS_BUCKET` | R2 binding | `wrangler.toml` (committed, `[[r2_buckets]]`) | bucket `kayfabe-logs-public`; write-only use (`put`); the Worker never reads or lists it |
| `LOGS_BASE` | public var | `wrangler.toml` `[vars]` | `https://logs.kayfabe.dev`; only a https origin on kayfabe.dev is accepted (the report's `log.url`) |
| (none) | secret | | no new secret; `deploy.mjs` is unchanged: it already passes `--x-provision=false` (as for `EVIDENCE_BUCKET`), so a bucket that does not exist FAILS the deploy instead of being created without its settings |

The bucket already exists and is public through the custom domain `logs.kayfabe.dev` (attached by the
coordinator on 2026-11-07, per the contract). Do not create it from a deploy.

Order (coordinator only; a coding lane never runs these):

1. Merge the PR to `next`, then the `next` -> master batch. Master's `runner.py` pins the deployed
   bundle, so the Worker is deployed only after master carries the new `deployment.json` hash.
2. Apply migration 0004 from the public API's directory, after looking at what is applied:
   ```sh
   cd ci/platform-api
   npx wrangler d1 migrations list kayfabe-platform --remote
   npx wrangler d1 migrations apply kayfabe-platform --remote
   ```
   `0004_ci_run_reports.sql` only adds tables and indexes (a test pins that it contains no ALTER, DROP,
   DELETE, UPDATE or INSERT and leaves the tables of 0001-0003 unchanged). A Worker deployed before the
   migration still publishes the log (the R2 write does not need D1); the report step logs one
   `RETRY_LATER` line per tick (why `error`) until the tables exist. The public API answers a run page
   without the new tables (no report, no subruns); `/v1/ci/subruns` and `/v1/ci/stats` answer a fixed
   500 until the migration is applied.
3. Deploy the CI Worker (`node ci/vast-broker/deploy.mjs <vars-file> --dry-run`, then without
   `--dry-run`); the helper refuses unless the bundle hashes to `deployment.json`.
4. Deploy the public API (`cd ci/platform-api && npx wrangler deploy`); its `LOGS_BASE` is in its
   `wrangler.toml`.
5. Check after the first run that ended: `https://logs.kayfabe.dev/vast-<run>-<attempt>-0/log.txt` and
   `report.json` answer 200; `GET https://api.kayfabe.dev/v1/ci/runs/vast-<run>-<attempt>-0` shows `log`,
   `subruns` and `report`; `npx wrangler d1 execute kayfabe-platform --remote --command "SELECT COUNT(*) FROM ci_subruns"`.

Rollback: remove the `[[r2_buckets]]` block with `LOGS_BUCKET` and redeploy (nothing is stored or
published; the report route still keeps one report per rental until the ledger expires it), or delete
`ROW_TAG_KEY` (the result store, and with it the report route, switch off). The objects in the bucket
and the D1 tables can stay.

### What the full log can and cannot contain

[CODE READ 2026-11-07; numbers are the committed limits, not measurements.]

- It is the text the box's reporter delivered to the Worker, whole, in order, joined, then redacted:
  the box's `[kf-report]` markers, its own lines, and the Worker's `[Worker] ...` lines (selection,
  provider status, close reason). Addresses, URLs, UUIDs, hashes, ANSI sequences, tabs and non-ASCII
  text are NOT changed (the display scrub of the runner, `src/sanitize.js`, is a different, unchanged
  path: it feeds the GitHub log and the status relay, never this file).
- The ledger keeps this text in `plog:<run key>:<n>` values (one per post, at most 60000 bytes each)
  next to the display relay (`log:<run key>:<n>`, 16384-byte chunks of sanitised text). Its only limit
  is the 16 MiB cap of the public log itself (`LOG_MAX_BYTES`): what does not fit is counted and named
  in a marker line at the end of the log. Both are deleted with the run's record `LOG_RETENTION_HOURS`
  (6) after the run ended (`Ledger.expire`); the R2 object has no expiry in this code.
- It CANNOT contain more than the box's reporter sends. The reporter (`scripts/ci/vast_report.py`,
  `Limits`) sends at most 3,000,000 bytes of request bodies in at most 1500 posts, cuts every line at
  4000 bytes (`...[line truncated, N bytes dropped]`), and when a cap binds keeps the END of the log and
  says `[kf-report] N bytes omitted`. The Worker closes a rental that sends more than `reportBytes`
  (4194304) or 2000 posts (`LIMIT`). So today the published log is at most about 3 MB of box text plus
  the Worker's lines: the 16 MiB cap is a bound that this channel cannot reach. NOT raised in this change:
  a larger channel needs a new box and a new Worker together (an old Worker closes the rental above 4 MiB),
  and the runner pinned in master reads the relay with its own 4 MiB budget. The way to do it later is an
  environment variable the Worker sets for new boxes (as `KF_RUN_REPORT`), with `reportBytes` raised in
  the same change.
- It CANNOT contain text the box never sent (output after the grace period, a box that was lost before
  it reported), nor text from reports the Worker refused (a closed rental answers 401).
- Redaction: exact values (the run token of every leg and its 16-character prefix and suffix, the nonces
  of every leg, the secret path, the Access pair, every Worker secret of at least 8 characters, and the
  Access pair and path the box was given at rent time, kept in the rent record so that a rotation while
  the run waits for publication does not leave the old values unredacted) and shapes (JWT, `Bearer`, presigned-URL
  parameters, private-key blocks, Cloudflare Access headers, Vast API keys, GitHub tokens, URLs with
  credentials, `password=`-style assignments of 8 or more characters). A secret that the Worker does not
  hold and that has none of these shapes (for example a bare random password, which the guest password is)
  is NOT recognised: the box-side evidence scanner covers the evidence bundle, not this log. This is the
  main residual risk of publishing the log whole. The same redaction runs over every string of
  report.json before it is written to the bucket or D1 (review of #282, F1).
- Forged lines: box text is stored apart from the Worker's own lines, and at publication a box line that
  starts with `[Worker] ` or `[kayfabe-log] ` is prefixed `[box] `, so the Worker's lines and the cap marker
  cannot be forged. Stage markers (`KF_PAYLOAD_STAGE_START/END`) can still be forged by a box and only steer
  that run's own `log_range`.

Known follow-ups (review of #282, not done in this change): the guest password is never known to the
Worker (a box-side stream redaction in `vast_report.py`, mirroring the evidence scanner, would close it);
the key-block scan is quadratic on 16 MiB of BEGIN lines with no END (about 5 s in the reviewer's probe,
bounded to about 4 MiB by the box channel); R2 `put` does not refuse to overwrite; `nosniff` and a
sandbox CSP belong in a Cloudflare Transform Rule on `logs.kayfabe.dev` (NOT APPLIED, see "Worker hardening", owner checklist); D1 calls in the publisher have no
timeout; the 0004 tables have no retention.


**CODE READ — J2 RV1 correction, 2026-11-07 (not deployed):** release plans remain
visible but a proposed matrix is refused before every rental, including cron
retries. A future executable matrix requires reviewed minima/ABI and no blockers,
plus selected-commit reporter receipt capability 1 and payload executor capability
1 in addition to box protocol 7. Today's payload declares executor capability 0.
Do not enable it by editing only status or flags. Release PASS requires the exact
matrix driver/subrun receipts; ordinary protocol-7 PASS rows cannot certify it.
An attributed planned subrun FAIL is sticky and never earns a retry. SPEC stays
disabled; enabling it plans and prices separate A/B leases and requires both lane
rows per die. See [the design and review corrections](../../docs/design/V3_RELEASE_MATRIX.md).

## Release rehearsal (2026-11-12)

CODE READ (`src/release.js` `planRehearsal`, `src/index.js` `batchRequest`/`adminStart`/`admit`, `src/tier.js`,
`src/github.js` `boxProtocol`, `ci/vast-admin/worker.js`, `scripts/ci/vast_payload.py`); GPU-free tests only
(`test/release-rehearsal.test.js`, `scripts/ci/test_vast_payload_rehearsal.py`, twenty-nine new mutants in
`scripts/mutate-tiers.mjs`, five in `scripts/ci/middle_apps_mutants.py`); **nothing is deployed, no Vast box has
run it.** Design and the exact scope: [V3_RELEASE_REHEARSAL.md](../../docs/design/V3_RELEASE_REHEARSAL.md).

What it is: an admin Start `{commit_sha, tier:"large", die:"AD102", rehearsal:true}` (the page has a
"Rehearsal" checkbox) that plans and rents the large payload on that one die through the normal admission, cost
and verdict path, without a tag and without clearing any matrix blocker. The plan, batch view and every verdict cell say the
driver sub-run matrix was NOT executed; the verdict is at most `REHEARSAL_PASS`; the legs never count toward a
release record and are never queued for the result store. A plain large Start is unchanged and is still refused
with `MATRIX_NOT_EXECUTABLE`. The large tier also sends the middle apps pair now ("large includes middle").

Vars the owner sets for the first rehearsal (public vars only; `deploy.mjs` accepts them; no secret and no
Cloudflare token is involved here):

| var | value | why |
|---|---|---|
| `RELEASE_ENABLED` | `true` | the kill switch; without it the plan says `RELEASE_DISABLED` |
| `MAX_CONCURRENT_RENTALS` | `2` (with `MAX_CONCURRENT_CHECK=1`, `MAX_CONCURRENT_SWEEP=1`) | a release leg gets cap - 1 = 1 slot; 1 is `NO_SLOTS`; a rehearsal needs one slot, not eight |
| `RELEASE_COST_CAP_USD` | optional, `12` suggested (default 40, must be <= `RELEASE_DAILY_USD` 40) | a tighter bound than the default; the default also passes |
| `RELEASE_RERUNS_PER_LEG` | `0` suggested for the first run | a failed leg cannot silently re-rent |
| `RELEASE_STAGES` | `[]` for the first run, or `["specviewperf"]` to add the SPEC lanes (two legs, A then B) | SPEC stays its own slot |
| `MIDDLE_APPS_ENABLED` | unset or `true`; `false` turns the apps pair off for middle, and a large plan or leg is then REFUSED (`APPS_DISABLED`) | the apps pair |
| `ROLLING_SPEND_USD` | at least the current rolling spend plus the estimate | the existing cap |

Unchanged on purpose: cost cap 40, credit reserve 8, daily limits, the 300 minute hard limit, `RENTING_ENABLED`.

Offline plan (`node ci/vast-broker/release-plan.mjs --market <offers.json> --rehearsal AD102`, with the vars
`RELEASE_ENABLED=true` and `MAX_CONCURRENT_RENTALS=2` and `--credit 43` as the header of that script describes), MEASURED with the Worker's own code on
2026-11-12: on the synthetic fixture market (`test/fixtures/release-market-synthetic.json`) the plan is admitted
with 1 leg, estimate 3.49 USD (two Windows gates on one box), and with `RELEASE_STAGES=["specviewperf"]` 2 legs,
estimate 7.92 USD; both are far under the cap 40 and the credit 43 (needs 8 + estimate). With the default
`MAX_CONCURRENT_RENTALS=1` the plan says `NO_SLOTS`. On the real offer snapshot of 2026-11-11 19:41Z
(`/root/night/vastdrv/offers_all.json`, KVM offers only, re-priced to a 300 GB disk) the same plan says
`NO_OFFER` for AD102: its four KVM 4090 offers are rejected (reliability 0.961, disk 136 GB, bad host 224600,
Hungary price). That snapshot is old; the live admin Plan decides.

Time (INFERRED from measured stage times, not measured for a large leg): a large leg runs the middle parts
(about 101 minutes on a 4090 host, MEASURED once on 2026-11-10) plus the second Windows gate (16 to 50
minutes) plus SPEC. With SPEC only the last lane leg (lane B, 133 minutes needed) carries the apps; lane A carries none, so the
apps no longer starve it (review S1). A SPEC stage that still lacks time ends `specviewperf_retry_time` (a retry,
never a pass); keep `RELEASE_RERUNS_PER_LEG=0` for the first run so it cannot re-rent.

Bundle pin. `deployment.json` `bundle_sha256` and `DEPLOYED_BUNDLE_SHA256` in `wrangler.toml` are updated in the
same change, by the documented rule above: `wrangler deploy --config wrangler.toml --dry-run --outdir <dir>`,
SHA-256 of `<dir>/index.js`, twice, identical: `384374d7176e9c9d92c6a94cb99a2735d55b5bae73bd09e288996b087b7d86a8`
(was `d7a30055f2b1e6ebd56f21b0404e7ac4a9484caf107552f3a52beb2717305b12`). There is no regeneration script; the
procedure is manual. Trap seen in my own dry-runs: the hash is reproduced only with `node_modules` physically inside the checkout
(`npm ci --ignore-scripts` there); with `node_modules` as a symlink to another directory the unchanged `next`
source gave `9b81d0ff...` instead of the pin, because esbuild writes the module paths into comments. Order after
merge: master must carry the new pin before the coordinator deploys (rule above); set `RELEASE_ENABLED=false`
before any rollback.

Not deployed here, and no run covers: that the live Worker accepts a rehearsal Start, that any box runs the
rehearsal payload, the live `/bench-data` route, and everything in "What it does not prove" of the design doc.

## Release matrix v2: one large run per family, CPU-vendor rule (2026-11-12)

STATUS: DESIGN-ONLY, 2026-11-12 for the deployment; the source is CODE READ and GPU-free tested in the draft PR
`claude/release-matrix-v2-20261112`. **Nothing is deployed, nothing was rented or run.** The owner-confirmed shape, the matrix data and the
planner/judge behaviour are in [V3_RELEASE_MATRIX.md](../../docs/design/V3_RELEASE_MATRIX.md) ("Release shape v2"). The matrix is still
`status: "proposed"` and every blocker stays, so a release Start is still refused (`MATRIX_NOT_EXECUTABLE`) after this deploy; the plan (rents nothing)
shows the new shape, the vendor cover and the recomputed estimate.

Vars the owner sets for the FIRST release (public vars; `deploy.mjs` accepts them; INFERRED values are marked):

| var | value | why |
|---|---|---|
| `RELEASE_ENABLED` | `true` | the kill switch (default false); set to `false` before any rollback deploy |
| `MAX_CONCURRENT_RENTALS` | `9`, with `MAX_CONCURRENT_CHECK=1` and `MAX_CONCURRENT_SWEEP=1` | 9 is the largest account cap (one digit); the release gets cap - 1 = 8 slots. 12 rentals with SPEC run in two waves (4 lane A + 4 middle, then 4 lane B), never 12 at once; the plan needs `parallel >= 8` (`PARALLEL_SLOTS`), one slot stays for the master gate |
| `RELEASE_COST_CAP_USD` | `30` (coordinator decision 2026-11-12; the owner's target was about 20; code default stays 40) | the plan is refused `COST_CAP` when its WORST-CASE estimate exceeds it. The worst case prices every large leg at the 300-minute limit, so on the SYNTHETIC fixture market it is about 25.6 USD for the 12 legs even with cheap hosts, which a cap of 20 would refuse. Real spend is expected to be lower (INFERRED, unmeasured) |
| `RELEASE_DAILY_USD` | `40` (default) | must be >= the cost cap |
| `RELEASE_RERUNS_PER_LEG` | `0` | no silent re-rent; a RETRY/UNATTRIBUTED leg is a human decision |
| `RELEASE_STAGES` | `["specviewperf"]` | adds the two SPEC lanes per large die; `[]` gives 8 rentals and two Windows gates per large box |
| `RELEASE_DAILY_RENTALS` | `24` (default) | 12 legs, with room for the checks |
| `RELEASE_MIDDLE_HARD_RUNTIME_MINUTES` | unset (default 240; INFERRED from 101 min measured once on a 4090 and a slow-host factor of about 2.3; lower only) | the hard limit and the price basis of a middle leg |
| `MIDDLE_APPS_ENABLED` | unset or `true` | a release plan refuses `APPS_DISABLED` otherwise |
| `ROLLING_SPEND_USD`, `ACCOUNT_DAILY_USD`, credit | at least the current spend plus the estimate; credit at least 8 + estimate | the existing caps |

Offline plan (rents nothing): `ci/vast-broker/release-plan.mjs` with an offer list and the vars above (usage in README.md, "Plan first"); the market must carry Vast's `cpu_name` per offer (live offers do; the committed
synthetic fixture has invented alternating AMD/Intel names). New refusal: `CPU_VENDOR_MISSING` (with `INCOMPLETE`). The batch view and the verdict carry
`cpu_vendor` (required, planned/confirmed, swaps, mismatched, unreported, missing).

Decisions the owner still has to make: see the PR description (cost cap versus worst case, the middle hard limit, whether lane B should run beside lane A,
what a vendor-less release is allowed to record).

Bundle pin (2026-11-12, release matrix v2). `deployment.json` `bundle_sha256` and `DEPLOYED_BUNDLE_SHA256` in `wrangler.toml` are
regenerated ONCE here for everything merged since the previous pin: the `#347` hosts Durable Object and the `#355` rehearsal path were merged without
regenerating it on purpose, so `next` carried a stale pin (`384374d7176e9c9d92c6a94cb99a2735d55b5bae73bd09e288996b087b7d86a8`) until this change. MEASURED 2026-11-12 with wrangler 4.152.0
and a PHYSICAL `node_modules` inside the checkout (a symlinked one gives a different hash, see above): two `wrangler deploy --config wrangler.toml
--dry-run --outdir <dir>` runs, SHA-256 of `<dir>/index.js`, identical: `52bb9a0b11b59cb52db6312a7a7dd1f3af14c688aa4cb5396adbc3c278ab2ed2`. Local dry-runs only: no upload, no deploy, no Worker call.

Bundle pin (2026-11-12, release resilience, `claude/release-resilience-20261113`). Regenerated ONCE at the end of that branch because `src/index.js` and `src/release.js` changed (a failed rental is replaced alone; design in `docs/design/V3_RELEASE_RESILIENCE.md`). Old pin `52bb9a0b11b59cb52db6312a7a7dd1f3af14c688aa4cb5396adbc3c278ab2ed2`, new pin `bf98dfcda3729cee7de0ee13e6bea46e2eaadbb20bfa4d0a5ff8caa01385a9e3` (the review round of the same branch moved it once more from `51ae370c7ae3df4189186745d0cf07110953fe17de348d636aa2e94345b920ac`), in all three places (`deployment.json`, `wrangler.toml`, this file). MEASURED 2026-11-12 with wrangler 4.152.0 and a physical `node_modules` in the checkout: two `wrangler deploy --config wrangler.toml --dry-run --outdir <dir>` runs gave identical SHA-256 of `<dir>/index.js`. Local dry-runs only: no upload, no deploy, no Worker call.
Order after merge: master must carry this pin before the coordinator deploys; set `RELEASE_ENABLED=false` before any rollback.


## Worker hardening (review 4 of 2026-11-13: F4, F5, F6, F8, F10)

STATUS: LIVE as source on `next` (merged), 2026-11-24; the Worker change is NOT DEPLOYED and two
configuration items are NOT APPLIED (checklist at the end of this section). Every item below is
[CODE READ + GPU-free tests]; nothing ran against Cloudflare or Vast.

**NOT APPLIED, 2026-11-24 (nothing was changed on Cloudflare by this document):**

1. `REAPER_SEEN` KV binding. The block is commented out at `ci/vast-reaper/wrangler.toml` lines 14-18,
   so the reaper still decides by label alone and a box that relabels itself is not reaped.
2. The `nosniff` / CSP response-header rule on `logs.kayfabe.dev` (a Cloudflare Transform Rule). Public
   log objects are served without those two headers until it exists.

- **F4, teardown by the proven id.** `Vast.destroy` verifies the instance id, the ledger's own
  `kf-ci-` label prefix and the onstart proof, but no longer the current label (a box-writable
  field). The reaper has no ledger: it deletes an instance whose label matches
  `kf-ci-<n>-<n>`, or an id it has itself seen under such a label (first-seen `start_date` must
  match). That memory is an optional KV binding `REAPER_SEEN`. **[NOT APPLIED]** The binding is
  commented out in ci/vast-reaper/wrangler.toml, so the deployed reaper decides by the label alone, as
  before the change; steps 1-2 of the owner checklist below apply it. Ids never seen under the label
  are never touched. Residual:
  a box that relabels before the first 5-minute tick sees it still escapes the reaper (the broker's
  own destroy covers it); an onstart rewritten through an instance key would still stop the broker's
  destroy (UNVERIFIED whether Vast allows either).
- **F5.** A host's heartbeat state change is stored at most once per 5 s (`HB_CHANGE_MIN_MS`); a
  held change is flushed by the next heartbeat, the liveness alarm or the socket close.
- **F6.** Every gateway response carries `X-Content-Type-Options: nosniff`; non-JSON ones also a
  deny-all CSP and an attachment disposition. R2 objects of the public log get a fixed inline
  filename. R2 cannot set `nosniff` or a CSP per object, so those two headers need a Cloudflare
  Transform Rule on `logs.kayfabe.dev` (response headers `X-Content-Type-Options: nosniff`,
  `Content-Security-Policy: default-src 'none'; sandbox`). **[NOT APPLIED]** It is a dashboard setting
  that no repository change or deploy step creates; step 3 of the owner checklist below applies it.
- **F8.** `deploy.mjs` refuses any file beside the hashed bundle other than wrangler's own
  `README.md` and `index.js.map`, re-hashes the file just before the upload, and sets
  `DEPLOYED_BUNDLE_SHA256` from the uploaded bytes (not from wrangler.toml). NOT done: the runner
  comparing the reported hash with the deploy log (needs a deploy log store and a `runner.py`
  change; `deployment.json` keeps its three fields because master's runner requires exactly them).
- **F10.** A box-reported PASS no longer decays a host's fault history (there is no attestation
  notion; the verdict is the box's word). The owner path is the internal `POST /admin/provider-success`
  `{machine_id, host_id}` (vast-admin does not forward it yet). `/internal/seed` serves nothing for
  a disabled box or seeder. The host-upgrade limiter keys IPv6 by /64 and evicts the oldest entry
  when full instead of refusing new addresses. The reaper default is 300 minutes.
- **Box Access pair and secret path (owner ruling 2026-10-24, restated 2026-11-13).** Both are
  treated as SECRETS toward everyone but the boxes: the Worker redacts them (and the path prefix,
  the full URL) in every private and public log, report and evidence path it writes, including the
  values the box held at rent time. Boxes receive them by design; they are not capabilities beyond
  reaching the Worker's edge, because every route still needs a run token.

### Owner checklist: configuration this section needs and that is NOT APPLIED

Only the owner (or a deploy step run by the owner) applies these. No coding lane, test or CI job does.
[CODE READ] for the commands, [UNVERIFIED] for their live effect: none has been run.

1. **Create the KV namespace for the reaper** (once; Cloudflare account of the reaper):
   ```sh
   cd ci/vast-reaper
   ../vast-broker/node_modules/.bin/wrangler kv namespace create REAPER_SEEN
   ```
   It prints a namespace id.
2. **Bind it and deploy the reaper.** In `ci/vast-reaper/wrangler.toml` uncomment the four lines of the
   `[[kv_namespaces]]` block (`binding = "REAPER_SEEN"`) and put the id from step 1 in `id`; land that
   change through a PR to `next`; then, from `ci/vast-reaper`:
   ```sh
   ../vast-broker/node_modules/.bin/wrangler deploy --dry-run
   ../vast-broker/node_modules/.bin/wrangler deploy
   ```
   The dry run must list `REAPER_SEEN` as a KV binding. Check after a tick that listed a `kf-ci-` box:
   `../vast-broker/node_modules/.bin/wrangler kv key get seen --binding REAPER_SEEN --remote` prints a JSON
   object of instance id to `start_date`. The reaper's cron, `REAPER_VAST_API_KEY` and vars do not change.
3. **Add the response-header rule for the public logs.** Cloudflare dashboard, zone `kayfabe.dev`, Rules,
   Transform Rules, Modify Response Header, new rule: expression `http.host eq "logs.kayfabe.dev"`;
   set static header `X-Content-Type-Options` to `nosniff`; set static header `Content-Security-Policy`
   to `default-src 'none'; sandbox`. Check with
   `curl -sI https://logs.kayfabe.dev/<run id>/log.txt`: both headers must appear on the response.
4. Until steps 1-3 are done, keep reading F4 and F6 above as source only: the reaper is label-only and the
   log domain serves without `nosniff` or a CSP.

## Bundle pin regenerated 2026-11-23

STATUS: LIVE, 2026-11-23 as source; NOT DEPLOYED. Local dry-runs only: no upload, no Worker call, no rental.

[MEASURED 2026-11-23, wrangler 4.152.0, physical `node_modules`] The pin on `next` was `afdcfe985b901192210da35ad661bc13ec96df189583d3cc22c3e8e98d88d369`
(set at `cbf74eb81`, which a dry-run of that commit reproduces). `next` at `90a658c31` bundles to
`6df4c71856b6ca53feeb773c04b78a186fa88939b6821a69d036398799ceb57b` (two dry-runs, identical), which is the new pin in `deployment.json`
and `wrangler.toml`. The source changed after the old pin without a regeneration: #375, #447, #446, #455, #459, #521, #483, #526, #528, #539
(`src/`, `defaults.json` and the new JSON tables the bundle imports changed; `package-lock.json` and `wrangler.toml` vars did not). Why CI missed it:
`worker-tests` installed with `--omit=dev`, so `test/bundle.test.js` skipped (INFERRED from the workflow; CI was green).

CI check (`worker-tests`): the install includes the dev dependencies, `node ci/vast-broker/scripts/check-bundle-pin.mjs` fails when either pin differs from a fresh
dry-run bundle or when wrangler is missing, and `node ci/vast-broker/scripts/bundle-pin-mutants.mjs` shows it killing a one-byte change of `src/index.js`, a
one-byte change of `defaults.json`, and a pin edited in one of the two files. [MEASURED 2026-11-23] On `next` before the pin change the check exits 1.

Order: master must carry the new pin before the coordinator deploys the Worker (rule above); set `RELEASE_ENABLED=false` before any rollback.

## gpu-vast hardening (2026-11-23)

STATUS: LIVE, 2026-11-23 as source; NOT DEPLOYED. Four causes of the four attempts of the last batch PR gate
(run 43348729279, 2026-11-13; analysis in `docs/CI_V3.md`, "gpu-vast failure causes"), each with a test that fails
without the change. Local tests only: no rental, no Worker call, no upload.

1. **A boot stuck on the `/dev/kvm` device error is a fatal provider signature.** `defaults.json`
   `providerPolicy.fatalSignatures` has a second rule, reason `KVM_DEVICE_ERROR`, source `status`, matching both
   `error gathering device information while adding custom device` and `/dev/kvm` in the provider's status message
   (case-insensitive, as every rule). It is confirmed like the others (two observations, `confirmationSeconds` 90 apart), so the box is
   destroyed as a PROVIDER_FAULT a few minutes after the first sighting and the bounded replacement starts, instead of
   waiting for the 75 minute boot timeout. `test/provider-kvm-device.test.js`.
2. **A replacement gets back the time the unusable legs took.** The payload's stage budget (`KF_SOFT_DEADLINE`) counts
   from the first rental, and `apps` starts only with 245 minutes left (`scripts/ci/vast_payload.py`). A replacement exists only
   because the earlier legs never posted (`retryEligible`), so its hard and soft deadlines move by the time since the
   first rental, at most `providerPolicy.replacementExtensionMinutes` (25) in all, and never beyond the runner's remaining wait
   budget less `admissionMarginMinutes` (a larger extension would be refused as `RUNNER_TIME`; a sweep runner, with a 200 minute
   budget against a 180 minute limit, gets at most 15). The session deadline (90 minutes) and the money bound
   (`runBudgetUsd`) do not change, so the extension adds no spend beyond the bound already admitted. The reservation re-checks the rule
   (`validExtension`). A leg's token expires with its deadline, so a replacement keeps the earlier legs' expiries (`priorReportExpiries`, parallel to
   `priorNonces`) and the publisher redacts each earlier token with its own expiry; a chain whose list is shorter than its nonces (it began on a Worker without the list) is redacted under every expiry the run is known to have used. `test/replacement-deadline.test.js`.
3. **The commit gap is released only by an unusable rental.** The marker `sha:<commit>` (one rental per commit, `SHA_GAP_HOURS`)
   is deleted when a run ends with verdict PROVIDER_FAULT, no box report ever (`firstReportAt` unset) and its replacement
   chain spent (`replacementExhausted`), by the same call that clears it when the create failed (`clearFailedSha`, which deletes
   the marker only if it names this run key, and only for the run's current leg: `Ledger.releaseUnusedMarker` compares the leg's nonce with the stored record's, so an overlapping request that still holds an earlier leg cannot drop the marker of the leg another request has reserved). Nothing else changes: a run whose box reported, a run with a replacement still
   allowed, a stopped or timed-out run and a PASS keep the gap. The spend rows (`cost:*`) are not touched, so the daily rental count, the daily and
   rolling USD caps and the credit reserve still apply to the re-run; at most `DAILY_RENTALS` (4) such re-runs fit in a day. Narrowed in
   `provider-policy.js` `unusedRental`; `test/sha-gap-provider-fault.test.js`; `sha-gap-mutants.mjs` shows that dropping any one condition fails
   a test. To restore the old rule, make `unusedRental` return false.
4. **`gate_reuse.py` replays any complete PASS, not only four stages.** The post-merge push run of master reuses the
   same-tree PR PASS instead of renting; the replay accepted only `stages=4`, and the pull-request gate plans more (the 2026-11-13
   PASS had seven; kfml makes it eight). It now takes the stage count from the frame, requires one PASS line per
   stage, no repeats, at most 16, and the base stages first in the order every tier plans them; a run that replaced an unusable box (up to
   `maxAttempts` rentals) is accepted too. The base list is the one list this file keeps (it is fetched alone, so it cannot
   import the payload); `scripts/ci/test_gate_reuse_stages.py` feeds the payload's own plan for every tier through the replay and fails when the
   payload's plan stops starting with it. For the push run the workflow and `gate_reuse.py` come from the merge commit, so this takes
   effect on the first push after the batch lands.

What the post-merge push run needs (2026-11-13: run 43389562598): its first attempt rented a box and the runner refused the Worker's answer at
`runner.py` line 862 (the manifest compare, INFERRED to be the bundle hash: master pinned `bf98dfcd...`), which left a commit marker, so the re-run
two minutes later got `BUDGET:sha-gap`. So it needs (a) a replayable PR PASS (item 4) so that it never rents, and (b) the deployed Worker bundle equal
to master's pin at that moment: deploy the new bundle only after the merge, as in "Coordinator order".

Pin: the Worker bundle changed (items 1 to 3 are in `src/` and `defaults.json`), so `deployment.json` `bundle_sha256` and
`wrangler.toml` `DEPLOYED_BUNDLE_SHA256` were regenerated with `scripts/check-bundle-pin.mjs` (the procedure of "Bundle pin
regenerated 2026-11-23"). [MEASURED 2026-11-23, wrangler 4.152.0, physical `node_modules`, two identical dry-runs] The new pin is
`2a0308fb314e8e263eddf496c1838e4d85622b0b7ec13d6564c5202d6dfa89ab` (it replaces `6df4c718...` of "Bundle pin regenerated 2026-11-23"). **Any further change under `src/` or `defaults.json` before the batch changes the bundle: re-measure the pin.**


## Bundle pin regenerated 2026-11-25 (tiers)

STATUS: LIVE as code on the RC1 integration branch, 2026-11-25 (`claude/rc1-worker-tiers-pin-20261125`); nothing deployed.
Owner rulings of 2026-11-18 (section AZ) and 2026-11-24 (section BE): `src/tier.js` no longer lists `specviewperf` in the large tier's
required `additionalStages` (it is `invokedStages`, which an operator adds with `RELEASE_STAGES`, off by default), and the `specviewperf` slot in
`defaults.json` carries `"required": false`. What the `gpu-vast` middle run requests is unchanged. Details: `docs/CI_V3.md`, "What a PR runs".

[MEASURED 2026-11-25, wrangler 4.152.0, clean `npm ci --ignore-scripts` with the dev dependencies, two identical dry-runs] The pin moved from
`2a0308fb314e8e263eddf496c1838e4d85622b0b7ec13d6564c5202d6dfa89ab` (the RC1 base) to
`5b7b95a7cf03003b4920be2f2f63389360d57df68a80b76aff7c2e1938904806`, in `deployment.json` and `wrangler.toml`. master pins `bf98dfcd...`. The DEPLOYED
Worker is unchanged: deploy it only after master carries this pin. **The Worker source is frozen after this change: any further change under `src/` or
`defaults.json` changes the bundle, so re-measure the pin.**
