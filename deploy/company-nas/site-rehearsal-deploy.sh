#!/usr/bin/env bash
# Run from the isolated NAS rehearsal folder. Only admin, ingest and worker are replaced.
set -euo pipefail
umask 077
base=$(pwd -P)
test "${base##*/}" = company-nas-proof-task_d11764e99a99
mode=${1:?expected deploy, refresh-ingest or rollback}
services=(admin ingest worker)
docker() { sudo -n docker "$@"; }

if [[ $mode == deploy ]]; then
    read -r claim_hash
    [[ $claim_hash =~ ^[0-9a-f]{64}$ ]]
    test "$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)" -ge 3145728
    test -z "$(docker ps -q --filter name=^/company-proof-fullvideos$)"
    test "$(ps -eo comm,args | awk '$1 ~ /^(docker|docker-buildx|buildkitd|buildctl)$/ && $0 ~ /build/ {n++} END {print n+0}')" -eq 0
    claim_id=$(printf "SELECT id FROM api_tokens WHERE token_hash='%s' AND 'mac:test'=ANY(scopes) AND revoked_at IS NULL AND expires_at>now();\n" "$claim_hash" |
        docker exec -i papercode-postgres psql -XqAt -v ON_ERROR_STOP=1 -U pc_owner -d papercode)
    unset claim_hash
    [[ $claim_id =~ ^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]]
    project_dir=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' papercode-admin)
    config_files=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' papercode-admin)
    printf '%s\n%s\n' "$project_dir" "$config_files" > compose-origin
    docker exec papercode-postgres pg_dump -Fc -U pc_owner -d papercode -t public.mac_test_requests > mac-approvals-before.dump
    test -s mac-approvals-before.dump
    printf 'services:\n' > rollback.yaml
    printf 'services:\n' > rehearsal.yaml
    for service in "${services[@]}"; do
        id=$(docker inspect -f '{{.Image}}' "papercode-$service")
        docker tag "$id" "papercode-$service:before-company-mac-rehearsal"
        printf '  %s:\n    image: papercode-%s:before-company-mac-rehearsal\n' "$service" "$service" >> rollback.yaml
        printf '  %s:\n    image: papercode-%s:company-mac-rehearsal\n' "$service" "$service" >> rehearsal.yaml
        if [[ $service == ingest ]]; then
            owners=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' papercode-ingest |
                python3 -c 'import json,re,sys
row=next(l for l in sys.stdin if l.startswith("MAC_TEST_OWNERS="))
owners=json.loads(row.split("=",1)[1]); owner=owners["mac-approval-trial"]
if not re.fullmatch(r"\d{15,22}",owner): raise ValueError("missing existing trial owner")
assert all(k not in owners for k in ("company-macos-capture","company-video-render"))
owners["company-macos-capture"]=owner
print(json.dumps(owners,separators=(",",":")))')
            printf "    environment:\n      MAC_TEST_OWNERS: '%s'\n      MAC_COMPANY_CLAIM_TOKEN_ID: '%s'\n" "$owners" "$claim_id" >> rehearsal.yaml
        fi
    done
fi

if [[ $mode == deploy || $mode == refresh-ingest ]]; then
    test "$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)" -ge 3145728
    test -z "$(docker ps -q --filter name=^/company-proof-fullvideos$ --filter name=^/company-proof-voice$)"
    if [[ $mode == refresh-ingest ]]; then services=(ingest); fi
    ADMIN_BASE=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' papercode-admin |
        awk '/^ADMIN_BASE=/{sub(/^ADMIN_BASE=/,""); print; exit}')
    [[ $ADMIN_BASE =~ ^/[a-z0-9]{8,}$ ]]
    export ADMIN_BASE
    for service in "${services[@]}"; do
        build=(build --target "$service" --build-arg ADMIN_BASE -t "papercode-$service:company-mac-rehearsal")
        if ! sudo -n --preserve-env=ADMIN_BASE docker "${build[@]}" "$base/site" > "build-$service.log" 2>&1; then
            printf 'build failed: %s\n' "$service" >&2
            exit 1
        fi
    done
    unset ADMIN_BASE
    override=rehearsal.yaml
elif [[ $mode == rollback ]]; then
    override=rollback.yaml
else
    exit 2
fi

{
    read -r project_dir
    IFS=, read -r -a files
} < compose-origin
cd "$project_dir"
compose=(compose --project-directory "$project_dir" -p papercode)
for file in "${files[@]}"; do compose+=(-f "$file"); done
apply() {
    docker "${compose[@]}" -f "$base/$1" config --quiet &&
    docker "${compose[@]}" -f "$base/$1" up -d --no-deps --no-build "${services[@]}" > "$base/apply-$1.log" 2>&1
}
verify() {
    for service in "${services[@]}"; do
        test "$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "papercode-$service")" = 'true 0' &&
        test "$(docker inspect -f '{{.Config.Image}}' "papercode-$service")" = "papercode-$service:$1" || return 1
    done
}
if apply "$override"; then
    sleep 6
    if [[ $mode != rollback ]] && verify company-mac-rehearsal; then
        echo 'Selected services are running on the rehearsal release.'
        exit
    elif [[ $mode == rollback ]] && verify before-company-mac-rehearsal; then
        echo 'Admin, ingest and worker are running on their original images.'
        exit
    fi
fi
if [[ $mode != rollback ]]; then
    apply rollback.yaml && verify before-company-mac-rehearsal && echo 'Restored prior images.' >&2
fi
exit 1
