#!/usr/bin/env bash
# Build, test and deploy the current commit to the NAS. See --help.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: scripts/deploy.sh [option]

  (no option)    Test, build, publish and deploy the current commit
  --check        Check the connection and show what is running; changes nothing
  --backup       Back up the database and copy it to this computer; doesn't deploy
  --rollback     Go back to the version that ran before the last deploy
  --tag TAG      Deploy an image that was already built
  --setup-key    Install your SSH key on the NAS, so it stops asking for a password
  --yes          Don't ask for confirmation

Settings go in scripts/deploy.env (copy scripts/deploy.env.example).
Each deploy also copies the database backup to ~/slavarr-backups (BACKUP_DIR), keeping the newest 20.
If the new version isn't healthy within 3 minutes, the old one is put back.
USAGE
}

say() { printf '\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\033[31mError: %s\033[0m\n' "$*" >&2; exit 1; }

action=deploy tag="" yes=""
while [ $# -gt 0 ]; do
  case "$1" in
    --check) action=check ;;
    --rollback) action=rollback ;;
    --backup) action=backup ;;
    --setup-key) action=setup ;;
    --tag) tag="${2:-}"; [ -n "$tag" ] || die "--tag needs a value"; shift ;;
    --yes) yes=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "Unknown option: $1" ;;
  esac
  shift
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$here/.."
config="${DEPLOY_CONFIG:-$here/deploy.env}"
[ -f "$config" ] || die "Missing $config. Copy scripts/deploy.env.example and fill it in."
# shellcheck disable=SC1090
. "$config"
: "${NAS_HOST:?Set NAS_HOST in $config}" "${NAS_USER:?Set NAS_USER in $config}"
repo="${IMAGE_REPO:-ghcr.io/ahuge/slavarr_py}"

# One shared connection, so a password is asked for at most once
sockets="$(mktemp -d)"
ssh_opts=(-p "${NAS_PORT:-22}" -o ConnectTimeout=10 -o ControlMaster=auto -o ControlPath="$sockets/%C" -o ControlPersist=120)
[ -z "${NAS_SSH_KEY:-}" ] || ssh_opts+=(-i "$NAS_SSH_KEY")
cleanup() {
  ssh "${ssh_opts[@]}" -O exit "$NAS_USER@$NAS_HOST" >/dev/null 2>&1 || true
  rm -rf "$sockets"
}
trap cleanup EXIT

if [ "$action" = setup ]; then
  key="${NAS_SSH_KEY:-$HOME/.ssh/id_rsa}.pub"
  [ -f "$key" ] || die "No public key at $key"
  ssh "${ssh_opts[@]}" "$NAS_USER@$NAS_HOST" \
    'umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; read -r k; grep -qxF "$k" ~/.ssh/authorized_keys || echo "$k" >> ~/.ssh/authorized_keys' < "$key"
  # A new connection that may only use the key. The NAS can lose it if its home folders weren't ready.
  ssh -p "${NAS_PORT:-22}" -i "${key%.pub}" -o ConnectTimeout=10 -o BatchMode=yes -o ControlPath=none \
    "$NAS_USER@$NAS_HOST" true || die "The key was copied, but the NAS doesn't accept it. Wait a minute and run --setup-key again."
  say "Key installed and working"
  exit 0
fi

# Runs a function from nas.sh on the NAS
nas() { ssh "${ssh_opts[@]}" "$NAS_USER@$NAS_HOST" sh -s -- "$repo" "$@" < "$here/nas.sh"; }

# Copies the backup the NAS just made to this computer. Never fails: a problem only prints a warning.
copy_backup() (
  dir="${BACKUP_DIR:-$HOME/slavarr-backups}"
  part=""
  trap '[ -z "$part" ] || rm -f "$part"' EXIT
  set +e
  umask 077
  mkdir -p "$dir" || { echo "Warning: couldn't create $dir; no backup copy was made." >&2; exit 1; }
  part="$(mktemp "$dir/.slavarr-partial.XXXXXX")" || { echo "Warning: can't write to $dir; no backup copy was made." >&2; exit 1; }
  if nas send-backup > "$part" 2>/dev/null && [ -s "$part" ] && [ "$(head -c 15 "$part")" = "SQLite format 3" ]; then
    name="slavarr-$(date +%Y-%m-%d-%H%M%S).db"
    mv "$part" "$dir/$name" && part="" && echo "Backup copied to $dir/$name"
  else
    echo "Warning: couldn't copy the database backup to this computer. The deploy is not affected." >&2
    exit 1
  fi
  # Keep the newest 20; only files named like our own are touched
  ls -1 "$dir" | grep -E '^slavarr-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{6}\.db$' | sort -r | tail -n +21 \
    | while IFS= read -r old; do rm -f -- "$dir/$old"; done
  exit 0
)

say "Checking $NAS_HOST"
current="$(nas current)" || die "Couldn't find the running bot on the NAS (see above)."
nas status
[ "$action" != check ] || exit 0

if [ "$action" = backup ]; then
  say "Backing up the database"
  nas backup || true
  copy_backup || true
  exit 0
fi

if [ "$action" = rollback ]; then
  tag="$(nas previous)" || die "There is no earlier deploy to go back to."
elif [ -z "$tag" ]; then
  [ -z "$(git status --porcelain --untracked-files=no)" ] || die "You have uncommitted changes. Commit them first."
  tag="$(git rev-parse HEAD)"
fi
[[ "$tag" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]] || die "Invalid tag: $tag"
image="$repo:$tag"
[ "$tag" != "$current" ] || { say "$tag is already deployed"; exit 0; }

if ! nas has "$image"; then
  docker info >/dev/null 2>&1 || die "Docker isn't running. Start Docker Desktop."
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    if [ "$tag" = "$(git rev-parse HEAD)" ]; then
      say "Building $image"
      # git archive uses only committed files, so .env can never end up in the image
      git -c core.autocrlf=false archive HEAD \
        | docker build --platform linux/amd64 --provenance=false -t "$image" -
    else
      docker pull "$image" || die "$image doesn't exist here, on the NAS or in the registry."
    fi
  fi
  if [ "$tag" = "$(git rev-parse HEAD)" ] && [ -z "${SKIP_TESTS:-}" ]; then
    say "Running the tests inside the image"
    git -c core.autocrlf=false archive HEAD tests pytest.ini | docker run --rm -i --network none "$image" \
      sh -c 'cd /app && tar -x && PYTHONPATH=src python -m pytest tests -q -p no:cacheprovider' || die "Tests failed."
  fi
fi

if [ -z "$yes" ]; then
  printf 'Replace %s\n   with %s? [y/N] ' "$current" "$tag"
  read -r answer < /dev/tty || die "No terminal to confirm on. Use --yes."
  [[ "$answer" =~ ^[Yy] ]] || die "Cancelled."
fi

if ! nas has "$image"; then
  if [ -z "${SKIP_PUSH:-}" ]; then
    say "Publishing the image"
    docker push -q "$image" || echo "Couldn't publish to the registry; continuing, as the NAS gets it directly."
  fi
  say "Copying the image to the NAS"
  # Sent over SSH, so the NAS doesn't need its own registry login
  # shellcheck disable=SC2016
  docker save "$image" | gzip | ssh "${ssh_opts[@]}" "$NAS_USER@$NAS_HOST" \
    "$(sed -n '/^# --- find docker/,/^# --- end/p' "$here/nas.sh")"'
    gunzip | $DOCKER load'
fi

say "Deploying"
deployed=0
nas deploy "$tag" && deployed=1
# The deploy backed up the database first; copy it whether or not the new version stayed
copy_backup || true
[ "$deployed" = 1 ] || die "The deploy failed."
say "Deployed $tag"
