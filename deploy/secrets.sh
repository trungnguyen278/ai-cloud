#!/bin/sh
# SPDX-License-Identifier: MIT
# Writes the production deployment's secrets, a file each in deploy/secrets/, which git
# ignores and deploy/compose.production.yaml mounts into its services (deploy/README.md):
#
#   sh deploy/secrets.sh
#
# It makes each file that is missing and keeps each one there, so it may run again: remove a
# file to make it anew, or run it after an upgrade, which may add one. The passwords are
# random; the URLs, and Redis's configuration, hold them; the signing keys come from the
# cloud's image, which must be built first; the tunnel's token, LiveKit's keys and Gemini's
# are asked for, read from the terminal without echo or from stdin, never from the command
# line, where any user of the machine sees them. It prints the files' names only.
#
# Each file is its owner's, readable by any user (0444, Docker's own default for a secret),
# so that each service reads it whatever its user, as Compose mounts a file as it is
# (docs.docker.com, "Services top-level elements", secrets). The directory lets in its owner
# only (0700), so that no other user of the machine reaches the files.
set -eu
umask 077

here=$(cd -- "$(dirname -- "$0")" && pwd)
dir=$here/secrets
part=
quiet=
made=

cleanup() {
    if [ -n "$quiet" ]; then stty echo; fi
    if [ -n "$part" ]; then rm -f -- "$part"; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p -- "$dir"
chmod 700 -- "$dir"

# begin NAME: a file to write NAME into, beside it, until it is whole.
begin() {
    part=$dir/.$1.part
    : >"$part"
}

# finish NAME: NAME in place, readable, once it holds something: in one step, over the one
# before, which mv asks about at a terminal without -f, as that one is read-only (POSIX, mv).
finish() {
    if ! grep -q '[^[:space:]]' "$part"; then
        echo "error: $1 came out empty" >&2
        exit 1
    fi
    chmod 444 -- "$part"
    mv -f -- "$part" "$dir/$1"
    part=
    made="$made $1 "
    echo "made $1"
}

# kept NAME: whether NAME is there, said so.
kept() {
    if [ -e "$dir/$1" ]; then
        echo "kept $1"
        return 0
    fi
    return 1
}

# password NAME: 32 random bytes, as hex, which needs no escaping in a URL.
password() {
    kept "$1" && return
    begin "$1"
    od -An -vtx1 -N32 /dev/urandom | tr -d ' \n' >"$part"
    echo >>"$part"
    if ! grep -Eqx '[0-9a-f]{64}' "$part"; then
        echo "error: $1 could not be drawn from /dev/urandom" >&2
        exit 1
    fi
    finish "$1"
}

# derive NAME PASSWORD BEFORE AFTER: BEFORE, the password, then AFTER; made anew with its
# password, and made from the one kept when it is missing.
derive() {
    case $made in
    *" $2 "*) ;;
    *) kept "$1" && return ;;
    esac
    begin "$1"
    secret=$(cat -- "$dir/$2")
    printf '%s%s%s\n' "$3" "$secret" "$4" >"$part"
    secret=
    finish "$1"
}

# The user and the database that the compose file gives PostgreSQL, and the stores' services.
password postgres_password
derive database_url postgres_password "postgresql://ai_cloud:" "@postgres:5432/ai_cloud"
password redis_password
derive redis_url redis_password "redis://:" "@redis:6379/0"
# What redis-server reads as its configuration, which keeps the password off its command line.
derive redis_conf redis_password "requirepass " ""

if ! kept signing_keys; then
    begin signing_keys
    if ! docker run --rm --pull never --network none ai-cloud signing-key >"$part"; then
        echo "error: signing_keys needs the cloud's image: build it first (deploy/README.md)" >&2
        exit 1
    fi
    finish signing_keys
fi

# ask NAME WHAT: NAME as it is given, on a line of the terminal, which does not show it, or of
# stdin: WHAT it is. skipped says whether nothing was given. A file that holds nothing is asked
# for again. (In no condition, where the shell would go on past what fails in it.)
ask() {
    skipped=
    if [ -s "$dir/$1" ]; then
        kept "$1"
        return
    fi
    if [ -t 0 ]; then
        printf '%s (Enter to skip): ' "$2" >&2
        quiet=1
        stty -echo
    fi
    given=
    IFS= read -r given || :
    if [ -n "$quiet" ]; then
        stty echo
        quiet=
        echo >&2
    fi
    given=$(printf '%s' "$given" | tr -d '[:space:]')
    if [ -z "$given" ]; then
        skipped=1
        return
    fi
    begin "$1"
    printf '%s\n' "$given" >"$part"
    given=
    finish "$1"
}

# without NAME: NAME, holding nothing, for the services that mount it and need it only when
# their configuration says so.
without() {
    begin "$1"
    chmod 444 -- "$part"
    mv -f -- "$part" "$dir/$1"
    part=
}

ask tunnel_token "The tunnel's token, from Cloudflare's dashboard"
if [ -n "$skipped" ]; then
    echo "skipped tunnel_token: cloudflared needs it, with the profile tunnel (deploy/README.md)"
fi

# LiveKit's, which the api, the worker and the agent read once deploy/local.toml names its
# server.
for each in "livekit_api_key API key" "livekit_api_secret API secret"; do
    name=${each%% *}
    ask "$name" "LiveKit's ${each#* }, from its project's settings"
    if [ -n "$skipped" ]; then
        without "$name"
        echo "skipped $name: a LiveKit server in deploy/local.toml needs it (deploy/README.md)"
    fi
done

# The model's, which the agent reads.
ask gemini_api_key "The Gemini API's key, from Google AI Studio"
if [ -n "$skipped" ]; then
    without gemini_api_key
    echo "skipped gemini_api_key: the agent says back what it hears without it (deploy/README.md)"
fi
