# Sourced by the deploy scripts, so every one of them finds the same stack on a server that runs
# more than one Teky (deploy/README.md section 12).

# The compose project: COMPOSE_PROJECT_NAME in the checkout's deploy/.env, else teky-prod.
stack_project() {
  local name
  name=$(sed -En 's/^[[:space:]]*(export[[:space:]]+)?COMPOSE_PROJECT_NAME[[:space:]]*=[[:space:]]*//p' "$1" 2>/dev/null | tail -n 1)
  name=${name%"${name##*[![:space:]]}"}
  name=${name#[\"\']}
  name=${name%[\"\']}
  name=${name:-teky-prod}
  if [[ ! $name =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
    echo "COMPOSE_PROJECT_NAME in $1 must be lowercase letters, digits, - and _, got '$name'" >&2
    return 1
  fi
  echo "$name"
}

# Fails when the project's containers were started from another checkout: a second checkout
# whose deploy/.env lost its COMPOSE_PROJECT_NAME would otherwise take over the first stack.
stack_owned_here() {
  local dir
  dir=$(docker ps -a --filter "label=com.docker.compose.project=$1" \
    --format '{{.Label "com.docker.compose.project.working_dir"}}' 2>/dev/null | grep -vxF "$PWD" | head -n 1 || true)
  if [[ -n $dir ]]; then
    echo "compose project $1 belongs to $dir, not $PWD; set COMPOSE_PROJECT_NAME in this checkout's deploy/.env" >&2
    return 1
  fi
}

# The first stack kept /var/backups/teky; any other gets its own, so two stacks never prune
# each other's backups or share a lock by accident.
stack_backup_dir() {
  if [[ $1 == teky-prod ]]; then
    echo /var/backups/teky
  else
    echo "/var/backups/$1"
  fi
}
