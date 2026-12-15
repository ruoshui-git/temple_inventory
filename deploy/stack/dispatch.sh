#!/usr/bin/env bash
set -Eeuo pipefail
# Install as /srv/kufang/bin/dispatch. Restrict each CI key's environment with:
# command="/srv/kufang/bin/dispatch --allow-env staging",restrict ssh-ed25519 ...
die() { echo "dispatch: $*" >&2; exit 1; }
allowed=
if [[ ${1:-} == --allow-env ]]; then
	[[ $# == 2 && $2 =~ ^(staging|production)$ ]] || die "invalid forced-command restriction"
	allowed=$2
	shift 2
fi
if [[ -n ${SSH_ORIGINAL_COMMAND:-} ]]; then
	read -r -a args <<<"$SSH_ORIGINAL_COMMAND"
else
	args=("$@")
fi
[[ ${args[0]:-} =~ ^(staging|production)$ ]] || die "unknown environment"
environment=${args[0]}
action=${args[1]:-}
[[ -z $allowed || $environment == "$allowed" ]] || die "environment is not allowed for this key"
case $action in
	deploy|promote)
		[[ $action != promote || $environment == staging ]] || die "promote is staging-only"
		[[ ${#args[@]} == 3 ]] || die "usage: ENV $action IMAGE (immutable ghcr digest)"
		[[ ${args[2]} =~ ^ghcr\.io/ruoshui-git/temple_inventory@sha256:[0-9a-f]{64}$ ]] ||
			die "usage: ENV $action IMAGE (immutable ghcr digest)"
		;;
	status)
		[[ ${#args[@]} == 2 ]] || die "usage: ENV status"
		;;
	refresh|stop) [[ $environment == staging && ${#args[@]} == 2 ]] || die "action is staging-only" ;;
	restore)
		# Database restore is deliberately operator-only, never a CI key action.
		[[ -z $allowed && -z ${SSH_ORIGINAL_COMMAND:-} && ${#args[@]} == 3 ]] || die "restore is operator-only"
		;;
	*) die "unsupported action" ;;
esac
script=/srv/kufang/$environment/deploy.sh
[[ -f $script && ! -L $script ]] || die "environment is not installed on this host"
# deploy.sh validates marker/site even for status. Never eval SSH input.
unset SSH_ORIGINAL_COMMAND
exec "$script" "${args[@]:1}"
