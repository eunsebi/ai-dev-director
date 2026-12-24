# Apps Director on demand

Build from a clean checkout at the repository root using
`docker build -f deploy/apps-director/Dockerfile -t apps-director:local .`.
Set `APPS_DIRECTOR_HOME` to the approved state directory and
`APPS_DIRECTOR_CLI_MODULES` to the existing Linux CLI packages directory.
Provision `home`, `data`, `runs`, `projects` and `limits` under the state
directory for UID and GID 3000. Keep the login files private in `home` and
keep the source repository and image build context separate from state.

Set `data/role_settings.json` to
`{"head":"claude","builder":"openai","reviewer":"claude"}`.
For each registered app, set its path below `/projects` and include its
Linux verification command in `data/projects.json`.

During a job, use `python3 deploy/apps-director/relay.py SSH_HOST LIMITS_DIR`
from the Mac at intervals below one minute. Stop the relay when the job ends.
The Director checks the latest Mac response before each model invocation.
A missing, stale or blocked response prevents the call.

Run these commands using the Compose file in this directory.

```sh
docker compose run --rm director limits
docker compose run --rm director run APP 'Approved development goal'
```

The job runs in the foreground, exits at completion, and leaves its result
in the mounted state directories for review.

## Mac verification handoff

The optional `compose.mac.yaml` overlay uses a private NAS mailbox supplied by
`APPS_DIRECTOR_MAC_MAILBOX`. It is shared by the on-demand Director and a
restricted SSH command on the NAS. No container port is published.
Configure `mac_source` on each opted-in project in `data/projects.json`. Projects registered by the company template (`verification_template`) also get `mac_platform` (default `ios`) and,
before their first Mac trial, one Mac-use approval (`apps-mac-setup`) per app. The Mac receiver handles it only when its
config has `setup_templates` (for example `{"ios": {"command": ["/usr/bin/xcrun", "swift", "test"], "timeout": 600}}`);
on approval it adds `apps[<app>] = {source, command, ..., "setup": "apps-mac-setup"}` to the same config file and never
replaces an entry the operator wrote. Until then the mission stays blocked with 「맥 사용 결재 대기」.
Use narrow file patterns and review the allowed source for credentials before
enabling the app. A bundle excludes local environment files, credential file
types and hidden tool state, and rejects links, unsafe paths and recognized
credential patterns. The Mac rechecks the bundle and enforces its own allowlist.

Use a dedicated SSH credential restricted to the mailbox command, with
forwarding, terminal access and arbitrary commands disabled. The forced command
invokes `PYTHONPATH=<Director checkout> python3 <checkout>/deploy/apps-director/mac_test.py mailbox <mailbox>`
as the mailbox owner. The receiver requires the exact SSH command `mac-mailbox-v1`.
The Mac verifies its pinned SSH host key. Keep this
credential and the existing approval token on the Mac. The token file must
contain only the bearer value and stay private.

For live activity, append `--activity-conf /path/to/ops.env` to the NAS forced command after the site supports `apps_mac_activity`. The existing ops sender format supplies the ingest URL and ops token. The mailbox still stores results if publishing is unavailable.

The Mac scheduler runs `python3 deploy/apps-director/mac_test.py tick <config.json>`
once per interval, with the Director checkout on `PYTHONPATH`. Use a dedicated
low-privilege Mac build account without development signing keys or personal
credentials. The config is local and specifies `state` (absolute 0700 directory),
`ssh_host` (restricted SSH profile), optional `ssh_config`, and `apps`.
Set `approval_settings_plist` to the existing Mac Director settings file to
read the approval origin and token in place. A standalone setup may specify
`approval_origin` (HTTPS) and `approval_token_file` instead.
Each entry under `apps` sets `source`
(allowed paths), `command` (local absolute executable with fixed arguments),
and optionally `timeout` (seconds).

- iOS Swift package fixture uses the existing build/test command from the Mac trial.
- For the Android fixture use the existing macOS build/test script as
  `trusted_script` with `command: ["/bin/bash"]` and
  `trusted_pass_line: "PASS: Hello, PaperCode!"`. Only the local trusted copy
  of the script runs. The received bundle supplies the app source.

With approval support deployed, the Mac pulls a manifest, registers its
app, change summary and SHA-256 (source fingerprint), waits for explicit Discord
approval, then downloads and verifies the matching bundle. Baseline and changed
source are separate requests, each executed at most once. A hold remains with the
approval service, a valid approval can renew its deadline, and a lost job after
claim is reported as consumed for operator follow-up. Only the outcome, counts,
approval time and request identity return to the NAS. Build logs and environment
variables stay out of the exchange. Stop the scheduled job to suspend pickups.

Run and resume with both Compose files and the usage relay active. The Director
exits while waiting for Mac evidence and continues the saved run with
`docker compose -f compose.yaml -f compose.mac.yaml run --rm director resume MISSION_ID`.

The [PaperCode approval patch](papercode-source-approval.patch) targets site
revision `c704c86`. It adds source-bound approval metadata to the existing
requests and includes the pending migration. Apply and verify the patch in a
PaperCode checkout. Deploy the migration and the updated Discord worker before
enabling `MAC_TEST_SOURCE_APPROVAL=1` on the updated ingest app. The Mac checks
the capability through `POST /v1/mac-test/request` with a body containing only
`sourceApproval: true`. The probe does not register a request. Existing approval requests without
source metadata keep their current behavior.

## Apps design and development on the Mac

The same scheduled receiver also handles two kinds of Apps work that the company publishes with
`python3 -m deploy.apps-director.apps_work_tick MAILBOX STATE` (one JSON message on stdin, one JSON reply):

- `apps-mac-design` renders the initial design with an installed headless Chromium.
- `apps-mac-dev` develops one approved app with AI workers, one step per receiver run.

Each bundle needs one Mac-use approval, which the site accepts by itself after 20 minutes without an answer.
Before any work the Mac recomputes every fingerprint and asks `POST /v1/mac-test/evidence` whether the owner
made this decision on this exact text. Add both entries to `apps` in the local receiver config:

```json
"apps-mac-design": {"browser": "/absolute/path/to/chrome-headless-shell"},
"apps-mac-dev": {
  "root": "/absolute/path/to/an/existing/apps/folder",
  "runner": "direct",
  "limits_tool": "/absolute/path/to/read-apps-limits",
  "timeout": 900,
  "models": {"high": {"claude": {"model": "opus"}}, "light": {"claude": {"model": "sonnet"}}}
}
```

`models` is optional and overrides the defaults per AI: `high` (Claude `opus`, Codex effort `high`) plans the work,
lays the skeleton and reviews the whole app once; `light` (Claude `sonnet`, Codex effort `medium`) does everything
else and moves to `high` for one try after it failed at the same problem. A flat `{"claude": {...}}` applies to both.

The whole app is reviewed once per bundle; later reviews look only at the earlier findings and the diff since the
last review. Text clipping is caught before the review by the required test `testLayoutFitsAllSizes`, which the
workers write: it computes sizes from the app's own type table, so it is not a rendering on an iPhone.
After three repairs that changed something, the owner is asked with the remaining problem. `root` holds one folder per app and must not be the home folder itself. Signed install files
need the existing `APPS_IOS_DEVELOPMENT_TEAM`. Remove the two entries to stop pickups.

`runner` picks where a worker runs (`core/apps_runners.py`); the default is `direct`.

- `direct`: the receiver makes git worktrees itself (`<root>/.worktrees/`) and starts each worker as a detached
  process. No other application has to be open. The launchd job needs no extra key for the worker to outlive the
  receiver, but it must not set `ProcessType` to `Background`: workers inherit it and builds run throttled.
- `orca`: the same worker inside an Orca terminal. Needs `"orca": "/Applications/Orca.app/Contents/Resources/bin/orca"`.

Without Orca the progress is on the board, in `<state>/apps-dev/<app>.log` (one line per change) and in
`<state>/apps-dev/logs/` (the output of each worker, `direct` only).

The receiver is a LaunchAgent, so it runs only while the account is logged in. With FileVault, work continues after
the owner logs in following a restart. While the Mac sleeps or is off nothing runs; afterwards the saved step goes on
with the files the interrupted worker left. That time counts neither as a failed attempt nor toward the four-hour
limit of a worker. A new worker starts only after the old one, and an AI that outlived it, are gone. When the Mac has
not reported for 45 minutes, the status from `apps_work_tick` says it is switched off.

Workers run through `core/apps_worker.py`, a one-shot wrapper, never through `orca agent launch` (which turns
permission checks off). Claude and Codex can write only to the app folder and temporary
files, have no network and cannot commit or push. Antigravity gets no write access and only reviews. The receiver
inspects the changed files and commits them under the name of the AI that made them. The tests run with
the same limits, also the ones inside the install build. Only xcodebuild, the signature checks and packing run outside.
xcodebuild gets a rewritten `Package.swift` with fixed values; dependencies, plugins, macros, binaries and unsafe flags
are refused. When a worker ends, the wrapper wakes the scheduled receiver.

The owner can pause a run on the site. The Mac asks `POST /v1/mac-test/paused` on every run and stops the worker
between two commands. The progress board needs `--activity-conf` on the NAS mailbox command; it sends a snapshot
only when the content changed and the Mac retries a refused one. Deploy the site before this version.

The company opts in with `COMPANY_APPS_MAC=1` next to its existing `COMPANY_MAC_*` values. The Director starts
these apps only as a reserve: `COMPANY_APPS_ENGINE=director` on the company side and a `director-reserve-on`
file in the auto-start control directory.

## Company cutover

Use `compose.yaml`, `compose.mac.yaml` and `compose.company.yaml` in that order.
Build the tested revision as `apps-director:local` or set
`APPS_DIRECTOR_COMPANY_IMAGE` to its versioned image. Keep the same private
state and registered projects. The `quota` job is the only service with a
writable quota mount. It reads Codex quota through the signed-in app server and
shares a snapshot with the foreground Director and the company intake command.
The snapshot expires after 15 minutes. Missing provider windows or measurements
block intake and model calls.

Every refresh first reads both Claude windows with the CLI `get_usage` control
request, which runs no model turn. The gated Haiku probe below remains for a
CLI or login that cannot answer it, and for opening an idle window (0% with no
reset time) when approved work waits.
Each refresh also writes `limits/share/usage.json` (numbers only, world
readable) for the management home on the same NAS. Antigravity is added to that
file when its own home is mounted at `/agy` in the `quota` service; see the
usage plan for installation and sign-in. It never enters the gating snapshot.
Run `docker compose ... run --rm quota` to publish a passive snapshot. Use
`quota_tick.py PRIVATE_COMPOSE ACTIVE_UNTIL_FILE ENV_FILE` in the approved NAS
cron to enable gated Haiku refresh. The host command reads the existing
company snapshot and newer vacation requests in a read-only PostgreSQL
statement and sends only the work-state fields to the quota container.
The work window stores its UNIX expiration in seconds. A missing or expired
window permits only passive reads. The quota job requires fresh working
state, blocks provider caps and prevents overlap. Haiku attempts are
reserved at least 30 minutes apart and capped at 48 per rolling 24 hours,
including failed attempts. `quota-probes.sqlite3` stores status and reported
numeric token counts. A missing count remains unknown.

Deploy the company client with a dedicated SSH profile restricted to
`company_gate.py STATE_DIR SNAPSHOT_FILE` on the NAS. Supply the exact original
SSH command `apps-company-v1`. The gate supports only quota reads, submission
and status for Apps requests. It exposes no Docker or start action.
Set `COMPANY_APPS_NAS_SSH_CONFIG` and `COMPANY_APPS_NAS_HOST` for the company
client, set `COMPANY_APPS_INTAKE` to that client, and opt in with
`COMPANY_APPS_LIMITS_VIA_INTAKE=1`. Other company quota readers retain their
current configuration.

Before replacing the company route, finish any Apps intake still assigned to
the Mac or account for it explicitly. After the company approval is recorded,
the operator starts a queued NAS request using
`docker compose ... run --rm director start-intake REQ_ID`.
Resume a paused job with its mission ID. The company client can only see status.

### iOS 설치 빌드

독립검토와 변경분 맥 시험을 통과하면 Director가 기존 시험의 소스 묶음과 승인 범위를
설치 빌드에 연결합니다. 회사의 기존 `status` 조회도 완료 미션의 요청을 처음 한 번
만들 수 있습니다. 응답의 `ios_install_build`에는 대기 중 `status: pending`과 요청 식별값,
완료 후에는 결과와 서명된 설치 묶음의 SHA-256 지문이 들어갑니다. 기존 공동 빌드 지문은 변경분
소스 지문입니다. 설치 묶음 지문은 별도로 대조합니다.

기존 맥 작업 승인 아래에서 단발 수신기가 테스트와 iOS 기기용 빌드를 실행합니다. 수신기 계정의
Xcode에 Apple 계정으로 로그인하고 필요한 아이폰을 연결·신뢰하고 개발자 모드를 켭니다. 터미널이나
예약 환경에 `APPS_IOS_DEVELOPMENT_TEAM`으로 무료 팀 식별자를 지정할 수 있습니다.
해당 값, Apple 계정 및 Xcode 로그는 결과에 포함되지 않습니다. 승인 만료나 서명 설정 부족은
`needs_owner`로 보고됩니다. 결과 재전송은 같은 요청을 사용합니다.

배출 달력 앱은 검토된 Swift 패키지와 데모 데이터로 앱·위젯 진입점을 만듭니다. 위젯은 데모의
기본 지역을 표시합니다. 새 Swift 패키지는 `Sources/InstallApp`, `Sources/InstallWidget`에
검토할 진입점, 그리고 두 타깃에서 불러올 수 있는 `InstallCore` 제품을 마련합니다.
설치 묶음은 맥 수신기 비공개 상태 폴더의
`ios-install-builds/<app>/<mission>/<build_fingerprint>/install.zip`에 보관합니다.
ZIP을 풀어 얻은 `InstallApp.app`은 Xcode의 기기 창에서 설치합니다. 무료 프로파일은 7일마다
재빌드·재설치가 필요합니다. 설치와 실기기 작동은 사람이 확인합니다.

### Automatic start after owner approval

On by default once the cron entry is installed. A short NAS cron job runs
`auto_start_tick.py PRIVATE_COMPOSE CONTROL_DIR ENV_FILE`. A `CONTROL_DIR/paused`
file stops new launches. Decisions made before the first tick are ignored. It records each pending Apps instruction
card, and after the owner's confirmation is recorded as done it runs one
`director auto-start` container, detached from the cron job. The queued request must repeat the
card exactly. Quota, vacation and single-run gates apply, and each approval gets
one attempt with no retry. Paused missions still need `resume`. See the
[rollout plan](자동-시작-적용-계획.md).
Restore the previous company intake and remove the opt-in to revert the route.
Preserve NAS requests and results for reconciliation before submitting again.

### Read-only web console

`compose.console.yaml` runs `console_ro.py`: the 8081 console files plus the GET
views the stage polls, nothing else (other methods get 405, chat, intake and
Solomon views are empty). Data and runs are mounted read-only, the login home and
the limits folder are not mounted (the limits panel stays empty), SQLite is opened immutable, and every response string is
masked for secrets and host addresses. Limits: 160 MB, 0.25 CPU, 64 processes. Set
`APPS_DIRECTOR_CONSOLE_IMAGE` in the cron env file to an image built from this
revision.

The existing two-minute auto-start cron starts `apps-director-console` for a
Director job container (button, auto start or manual compose run). In automatic
mode the console exits after the operator lock has been free for three minutes,
or after eight hours. The same cron consumes the console on/off requests in
`ops_actions`. A forced preview uses the claim time plus 60 minutes as its
deadline and the console enforces that deadline itself. Manual stop or expiry
closes the console for the rest of the current mission. The button snapshot
carries `console` and `console_forced_until` (Unix seconds).

Before updating the cron scripts, apply PaperCode migration
`0035_apps_director_console_controls` and build the updated console image. Use
the same private env file and schedule. The main Director job image does not
need a rebuild for this change.

No port is published. The container joins the external network `apps-console`,
which the PaperCode compose file creates as internal and attaches only to the
admin app. The admin app proxies `GET {ADMIN}/ops/apps-director/console/…`
after its usual Access and session checks.
