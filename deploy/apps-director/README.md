# Apps Director on demand

Build from a clean checkout at the repository root using
`docker build -f deploy/apps-director/Dockerfile -t apps-director-phase1:local .`.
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
Configure `mac_source` on each opted-in project in `data/projects.json`.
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
