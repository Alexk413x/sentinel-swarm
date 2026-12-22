#!/usr/bin/env bash
set -euo pipefail

mode=interactive
case "${1:-}" in
  --headless | --bg | --results)
    mode="${1#--}"
    shift
    ;;
esac
root="$(cd "$(dirname "$0")/.." && pwd)"
if [ "${1:-}" = --prd ]; then
  prd_file="$root/scripts/prds/${2:?--prd needs a name from scripts/prds}.md"
  [ -f "$prd_file" ] || { echo "no PRD at $prd_file" >&2; exit 1; }
  prompt="$(cat "$prd_file")"
  shift 2
elif [ -z "${1:-}" ] && [ -n "${SMOKE_PRD_FILE:-}" ]; then
  prompt="$(cat "$SMOKE_PRD_FILE")"
else
  prompt="${1:-Create hello.py. When it runs, it writes the text Hello, world! to hello_world.txt in the current folder.}"
fi
run_dir="$root/runs/hello"
host="$run_dir/host"
# Each run installs from its own marketplace, so smoke runs of two hosts never share one.
market="sentinel-swarm-smoke-$(date +%s)-$$"
market_file="$run_dir/marketplace"
claude_bin="${CLAUDE_BIN:-claude}"
config_dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
export SENTINEL_SWARM_CLAUDE="${SENTINEL_SWARM_CLAUDE:-$claude_bin}"

. "$root/scripts/lib.sh"

# Runs a ledger module from a plugin folder on the base interpreter, as the hooks and skills do.
ledger_at() {
  local plugin="$1"
  shift
  python -I -S "$(win "$plugin/mcp/launch/ledger.py")" "$@"
}

marketplace_state() {
  python -c '
import json, os, sys
def load(name):
    try:
        with open(os.path.join(sys.argv[1], name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}
market = sys.argv[2]
source = (load("known_marketplaces.json").get(market) or {}).get("source") or {}
path = str(source.get("path") or "").rstrip("/\\")
if source.get("source") != "directory" or os.path.basename(path) != market:
    sys.exit()
installed = load("installed_plugins.json")
records = installed.get("plugins", installed).get("sentinel-swarm@" + market) or []
users = [str(r.get("projectPath") or r.get("scope")) for r in records if isinstance(r, dict)]
print("kept " + ", ".join(users) if users else "remove")
' "$(win "$config_dir/plugins")" "$1"
}

run_live() {
  [ -f "$host/.sentinel-swarm/ledger.db" ] || return 1
  python -c '
import sqlite3, sys
try:
    conn = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
    row = conn.execute("SELECT ended_at FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
except sqlite3.Error:
    sys.exit(1)
sys.exit(0 if row is not None and row[0] is None else 1)
' "$(win "$host/.sentinel-swarm/ledger.db")"
}

# The marketplace goes only once no install uses it: removing it uninstalls every plugin from it,
# in every project.
teardown() {
  local old state
  old="$(cat "$market_file" 2>/dev/null || true)"
  if [ -d "$host/.claude" ]; then
    if [ -n "$old" ]; then
      (cd "$host" && "$claude_bin" plugin uninstall "sentinel-swarm@$old" \
        --scope project) >/dev/null 2>&1 || true
    fi
    (cd "$host" && "$claude_bin" plugin uninstall codebase-kg@alexk413x \
      --scope project --keep-data) >/dev/null 2>&1 || true
  fi
  [ -n "$old" ] || return 0
  state="$(marketplace_state "$old")"
  case "$state" in
    remove)
      (cd "$host" 2>/dev/null || cd "$root"
        "$claude_bin" plugin marketplace remove "$old") >/dev/null 2>&1 || true
      if [ "$(marketplace_state "$old")" = remove ]; then
        echo "teardown: could not remove the $old marketplace;" \
          "run: claude plugin marketplace remove $old" >&2
      fi
      ;;
    kept*)
      echo "teardown: the $old marketplace stays: ${state#kept } still uses it" >&2
      return 0
      ;;
  esac
  # Skips a file a live session still has open instead of forcing the removal.
  rm -rf "${TMPDIR:-/tmp}/$old" "$config_dir/plugins/cache/$old" 2>/dev/null || true
}

# Uninstalling while the run goes on would break its sessions' hooks, which find the plugin
# through the install record.
teardown_after_run() {
  if run_live; then
    echo "The run is still going. When it ends: bash scripts/smoke.sh --results" >&2
  else
    teardown
  fi
}

report_results() {
  for script in hello.py hello_world.py; do
    if [ -f "$host/$script" ]; then
      (cd "$host" && python "$script") || echo "python $script exited with status $?" >&2
    fi
  done
  if [ -f "$host/hello_world.txt" ]; then
    echo "hello_world.txt: $(cat "$host/hello_world.txt")"
  else
    echo "hello_world.txt: missing"
  fi
  echo "Results: $run_dir"
  echo "Report:  $host/.sentinel-swarm/report.md"
  echo "Ledger:  $host/.sentinel-swarm/ledger.db"
}

if [ "$mode" = results ]; then
  report_results
  echo
  # || rc=$? instead of a bare call: set -e would otherwise stop the script here on a FAIL
  # check, skipping the exit below that turns it into this script's own exit code.
  rc=0
  ledger_at "$root" checklist --repo "$(win "$host")" || rc=$?
  teardown_after_run
  exit "$rc"
fi

# A background or headless session cannot answer the trust prompt, and -p does not count as
# accepting it. Checking first also keeps the launcher from printing the trust command twice.
if [ "$mode" = bg ] || [ "$mode" = headless ]; then
  mkdir -p "$host"
  # Claude Code asks for trust only at a git root: a plain folder takes its parent repo's
  # trust, so the trust command below would show no prompt in a host without .git.
  [ -e "$host/.git" ] || git init -q -b main "$host"
  ledger_at "$root" setup --check-trust --repo "$(win "$host")" || exit 1
fi

# An earlier run's install and marketplace go first: Windows empties the temp folder that the
# marketplace record points at.
teardown

# The run installs the plugin from a clean copy of its files. Installing from the repo would
# copy runs/ and mcp/.venv into the plugin cache.
# A fresh folder per run, named after its marketplace: an open session can hold files in an
# earlier copy.
plugin_dir="${TMPDIR:-/tmp}/$market"
mkdir -p "$plugin_dir"
(cd "$root" && tar cf - --exclude=.venv --exclude=__pycache__ --exclude=.pytest_cache \
  --exclude=.ruff_cache .claude-plugin assets skills hooks templates types mcp) |
  (cd "$plugin_dir" && tar xf -)

# Installs under its own dev version instead of the repo's pinned version, so this run's
# install never replaces a cached copy another session still has open.
base_version=$(python -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])"   "$(win "$root/.claude-plugin/plugin.json")")
dev_version="$base_version-dev.$(date +%s)"
python -c "import json,sys; p=sys.argv[1]; d=json.load(open(p)); d['version']=sys.argv[2]; \
json.dump(d, open(p, 'w'), indent=2)" \
  "$(win "$plugin_dir/.claude-plugin/plugin.json")" "$dev_version"

# A one-plugin directory marketplace for the copy. The codebase-kg dependency comes from the
# alexk413x marketplace, which this marketplace must allow.
cat > "$plugin_dir/.claude-plugin/marketplace.json" <<EOF
{
  "name": "$market",
  "owner": { "name": "Alexk413x" },
  "allowCrossMarketplaceDependenciesOn": ["codebase-kg", "accessibility-tools", "cartographer"],
  "plugins": [{ "name": "sentinel-swarm", "source": "./" }]
}
EOF

# Empties the folder instead of deleting it: Windows refuses to delete a folder that a shell has open.
mkdir -p "$run_dir"
find "$run_dir" -mindepth 1 ! -path "$host" -delete
mkdir -p "$host/.claude" "$host/knowledge"
echo "$market" > "$market_file"
cd "$host"

cat > README.md <<'EOF'
# hello-host

A scratch repo for the sentinel-swarm smoke test.
EOF

# pytest writes bytecode beside the tests; untracked, a Coder's git status reports it as a
# change outside its claim.
echo '__pycache__/' > .gitignore

cat > pyproject.toml <<'EOF'
[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["."]
EOF

sed -e 's|^test_command:.*|test_command: python -m pytest -q -p no:cacheprovider {target}|' \
  -e 's|^full_target:.*|full_target: tests|' \
  "$root/templates/sentinel-swarm.local.md.example" > .claude/sentinel-swarm.local.md

cat > "$run_dir/graph.json" <<EOF
{
  "codebase": "hello-host",
  "root": ".",
  "language": "python",
  "generated": "$(date +%F)",
  "covers": ["**/*.py"],
  "nodes": [
    {
      "id": "readme",
      "kind": "doc",
      "description": "Describes the scratch repo used for the sentinel-swarm smoke test.",
      "section": "DOCS",
      "anchors": ["README.md"],
      "edges": []
    }
  ]
}
EOF

# -b main: some machines default init.defaultBranch to something else, and repo_check's
# obvious_start needs a base branch it can resolve without a base_branch override.
git init -q -b main
git config core.autocrlf false

# sentinel-swarm depends on codebase-kg@alexk413x, and Claude Code refuses to load a plugin whose
# dependency is not installed for the project.
"$claude_bin" plugin marketplace add --scope project Alexk413x/marketplace >/dev/null
"$claude_bin" plugin install codebase-kg@alexk413x --scope project -y >/dev/null
kg_dir="$(python -c '
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as f:
    records = json.load(f)["plugins"].get("codebase-kg@alexk413x") or []
host = os.path.normcase(os.path.realpath(sys.argv[2]))
for r in records:
    if r.get("scope") == "project" and os.path.normcase(os.path.realpath(r.get("projectPath") or "")) == host:
        print(r["installPath"])
        break
else:
    sys.exit("codebase-kg@alexk413x has no project install for " + sys.argv[2])
' "$(win "$config_dir/plugins/installed_plugins.json")" "$(win "$host")")"
uv run --no-project --quiet "$kg_dir/mcp/launch/kg_cli.py" build "$(win "$run_dir/graph.json")" \
  -o "$(win "$host/knowledge/code_graph.db")"

# A project-scope install, not --plugin-dir: the launcher does not resolve --plugin-dir. The
# installed copy lives in the plugin cache, outside host/, so Claude Code does not ask before a
# Coder's writes.
"$claude_bin" plugin marketplace add --scope project "$(win "$plugin_dir")" >/dev/null
"$claude_bin" plugin install "sentinel-swarm@$market" --scope project -y >/dev/null
version=$(python -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])" \
  "$(win "$plugin_dir/.claude-plugin/plugin.json")")
installed="$config_dir/plugins/cache/$market/sentinel-swarm/$version"

swarm() {
  local module="$1"
  shift
  ledger_at "$installed" "$module" --repo "$(win "$host")" "$@"
}
launch() { swarm launch "$@"; }

# Setup runs before the commit: it edits .claude/settings.local.json, and a tracked file that
# changes during the run shows up in the Coders' git status checks.
swarm setup
if [ -n "${SMOKE_SETTINGS:-}" ]; then
  # host_settings.py writes YAML, so it runs in the dev environment, which has PyYAML.
  uv run --quiet --project "$(win "$root/mcp")" --frozen \
    python "$(win "$root/scripts/host_settings.py")" --repo "$(win "$host")" \
    --override "$(win "$SMOKE_SETTINGS")"
fi

git add -A
git commit -q -m init

case "$mode" in
  headless)
    # The transcript stays outside host/ so the swarm never sees it in git status or a Glob.
    launch --headless --transcript "$(win "$run_dir/transcript.jsonl")" "$prompt" \
      2> "$run_dir/stderr.txt" || echo "the launcher exited with status $?" >&2
    report_results
    teardown_after_run
    ;;
  bg)
    # The launcher refuses an untrusted repo and prints the one command that trusts it.
    launch --bg "$prompt"
    echo "When it finishes: bash scripts/smoke.sh --results"
    ;;
  *)
    launch "$prompt" || echo "the launcher exited with status $?" >&2
    report_results
    teardown_after_run
    ;;
esac
