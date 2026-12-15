#!/usr/bin/env bash
set -Eeuo pipefail
# Offline: every invalid marker/site combination must fail before docker runs.
source_dir=$(dirname -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")")
test_root=$(mktemp -d)
trap 'rm -rf -- "$test_root"' EXIT
mkdir "$test_root/bin"
export DOCKER_CALLS=$test_root/docker-calls
cat >"$test_root/bin/docker" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$DOCKER_CALLS"
exit 91
STUB
chmod +x "$test_root/bin/docker"
export PATH=$test_root/bin:$PATH
image=ghcr.io/ruoshui-git/temple_inventory@sha256:$(printf '%064d' 0)
seed_digest=sha256:$(printf '%064d' 1)
checks=0
refuse() {
	: >"$DOCKER_CALLS"
	if "$@" >"$test_root/output" 2>&1; then
		cat "$test_root/output" >&2
		echo "FAIL: accepted invalid configuration/command: $*" >&2
		exit 1
	fi
	[[ ! -s $DOCKER_CALLS ]] || { echo "FAIL: Docker called before refusal: $*" >&2; exit 1; }
	checks=$((checks + 1))
}
for environment in staging production; do
	dir=$test_root/$environment
	mkdir "$dir"
	cp "$source_dir/"*.sh "$dir/"
	case $environment in
		staging) site=staging.kufang.online ;;
		production) site=kufang.org ;;
	esac
	for marker in sample staging production unknown missing; do
		for candidate in "$site" other.example.test ${site}.evil staging.kufang.online kufang.org ''; do
			[[ $marker != "$environment" || $candidate != "$site" ]] || continue
			printf 'SITE_NAME=%s\nDB_ROOT_PASSWORD=dummy\n' "$candidate" >"$dir/.env"
			if [[ $marker == missing ]]; then rm -f "$dir/ENVIRONMENT"; else printf '%s\n' "$marker" >"$dir/ENVIRONMENT"; fi
			refuse bash "$dir/deploy.sh" status
			refuse bash "$dir/deploy.sh" deploy "$image"
			refuse bash "$dir/deploy.sh" reinstall "$image" --confirm-site "$site"
			refuse bash "$dir/deploy.sh" refresh
			refuse bash "$dir/deploy.sh" promote "$image"
			refuse bash "$dir/deploy.sh" stop
			refuse bash "$dir/deploy.sh" restore /tmp/not-a-backup
			refuse bash "$dir/bootstrap.sh" "$image"
			refuse bash "$dir/backup.sh"
		done
	done
	printf '%s\n' "$environment" >"$dir/ENVIRONMENT"
	printf 'SITE_NAME=%s\nDB_ROOT_PASSWORD=dummy\n' "$site" >"$dir/.env"
	refuse bash "$dir/deploy.sh" deploy 'ghcr.io/ruoshui-git/temple_inventory:main'
	refuse bash "$dir/deploy.sh" promote 'ghcr.io/ruoshui-git/temple_inventory:main'
	refuse bash "$dir/deploy.sh" reinstall 'ghcr.io/ruoshui-git/temple_inventory:main' --confirm-site "$site"
	refuse bash "$dir/deploy.sh" reinstall "$image"
	refuse bash "$dir/deploy.sh" reinstall "$image" --confirm-site wrong.site
	refuse bash "$dir/deploy.sh" status extra
	refuse bash "$dir/deploy.sh" deploy "$image" invalid
	refuse bash "$dir/deploy.sh" deploy "$image" "$seed_digest"
	refuse bash "$dir/bootstrap.sh" "$image" extra
	refuse bash "$dir/backup.sh" extra
	if [[ $environment != staging ]]; then
		refuse bash "$dir/deploy.sh" refresh
		refuse bash "$dir/deploy.sh" promote "$image"
		refuse bash "$dir/deploy.sh" stop
	fi
	# A valid status without any installed image is permitted without Docker.
	: >"$DOCKER_CALLS"
	bash "$dir/deploy.sh" status >/dev/null
	refuse bash "$dir/deploy.sh" status seed-digest
	[[ ! -s $DOCKER_CALLS ]] || exit 1
	checks=$((checks + 1))
done
refuse env SSH_ORIGINAL_COMMAND='production deploy invalid' bash "$source_dir/dispatch.sh" --allow-env staging
refuse env SSH_ORIGINAL_COMMAND='staging restore /tmp/backup' bash "$source_dir/dispatch.sh" --allow-env staging
refuse env SSH_ORIGINAL_COMMAND="staging reinstall $image --confirm-site staging.kufang.online" bash "$source_dir/dispatch.sh" --allow-env staging
refuse env SSH_ORIGINAL_COMMAND='staging status; id' bash "$source_dir/dispatch.sh" --allow-env staging
refuse env SSH_ORIGINAL_COMMAND='sample status' bash "$source_dir/dispatch.sh" --allow-env staging
refuse env SSH_ORIGINAL_COMMAND='staging status seed-digest' bash "$source_dir/dispatch.sh" --allow-env staging
refuse env SSH_ORIGINAL_COMMAND='../../tmp status' bash "$source_dir/dispatch.sh"
refuse env SSH_ORIGINAL_COMMAND="production promote $image" bash "$source_dir/dispatch.sh" --allow-env production
refuse env SSH_ORIGINAL_COMMAND="staging promote $image" bash "$source_dir/dispatch.sh" --allow-env production
for invalid in 'staging promote' 'staging promote ghcr.io/ruoshui-git/temple_inventory:main' "staging promote $image extra"; do
	refuse env SSH_ORIGINAL_COMMAND="$invalid" bash "$source_dir/dispatch.sh" --allow-env staging
done
sed "s|^script=/srv/kufang/|script=$test_root/|" "$source_dir/dispatch.sh" >"$test_root/dispatch.sh"
cat >"$test_root/staging/deploy.sh" <<'STUB'
#!/usr/bin/env bash
set -eu
[[ -z ${SSH_ORIGINAL_COMMAND:-} ]]
printf '%s\n' "$@"
STUB
chmod +x "$test_root/staging/deploy.sh"
[[ $(SSH_ORIGINAL_COMMAND="staging promote $image" bash "$test_root/dispatch.sh" --allow-env staging) == "promote"$'\n'"$image" ]]
for invalid in "deploy $image" "sample deploy $image" "sample status" \
	"staging deploy $image $seed_digest" "production deploy $image $seed_digest" "staging promote $image $seed_digest"; do
	refuse env SSH_ORIGINAL_COMMAND="$invalid" bash "$test_root/dispatch.sh"
done
# A retired environment marker must fail even when the directory matches it.
mkdir "$test_root/sample"
cp "$source_dir/"*.sh "$test_root/sample/"
printf 'sample\n' >"$test_root/sample/ENVIRONMENT"
printf 'SITE_NAME=sample.example.test\nDB_ROOT_PASSWORD=dummy\n' >"$test_root/sample/.env"
refuse bash "$test_root/sample/deploy.sh" deploy "$image"
refuse bash "$test_root/sample/bootstrap.sh" "$image"
refuse bash "$source_dir/dispatch.sh" --allow-env sample status
printf 'PASS: %s offline guard checks; no Docker calls\n' "$checks"
