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
