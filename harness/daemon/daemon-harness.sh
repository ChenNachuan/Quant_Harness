#!/usr/bin/env bash
# Assembles team components into the profile workspaces directory.
#
# Usage: daemon-harness.sh <workspaces-dir> <harness-root>
#
# Reads <harness-root>/harness/daemon/_COMPONENTS (optional; the .example file
# is a template you copy). Each row is:
#
#   name|repo|ref|plugin-subpath|build-cmd
#
# A "-" field means empty. build-cmd may itself contain "|".
#
# Component layout under <workspaces-dir>/harness/ (distinct from the
# harness-repo tree at <workspaces-dir>/harness-src/):
#
#   .versions/<name>/<sha>/                 one shallow clone per resolved commit
#   <name> -> .versions/<name>/<sha>/       the live symlink, replaced atomically
#
# Guarantees this script must keep:
#   - idempotent: re-running against an already-assembled root is a no-op
#   - additive: one failing component is a warning, not a fatal error
#   - atomic writes: readers never observe a half-written plugins.conf
#   - bounded: older version directories are dropped, but the live one never is
# Deployment boundary: this checkout, the workspace root, .quant-current,
# .quant-releases and the component cache must be owned by the installer and
# mounted read-only for task users. Only issue-context and task directories
# should be writable by those users. Mode bits cannot isolate a shared UID.
set -euo pipefail

WORKSPACES_DIR="${1:?workspaces-dir}"
HARNESS_ROOT="${2:?harness-root}"

# Serialize setup, including component cache changes. Keep the advisory
# lock across exec so killing the setup process releases it automatically.
if [[ ${3:-} != --locked ]]; then
  exec python3 -I - "$0" "$WORKSPACES_DIR" "$HARNESS_ROOT" "$BASH" <<'LOCK'
import fcntl, os, sys
from pathlib import Path

script, root, source, bash = sys.argv[1:]
ws = Path(root).absolute()
if not ws.exists():
    ws.mkdir(parents=True, exist_ok=True)
    os.chmod(ws, 0o700)
if ws.is_symlink() or ws.stat().st_mode & 0o022 or ws.stat().st_uid != os.geteuid():
    sys.exit("unsafe workspace owner, permissions or symlink")
if any(c in str(ws) for c in ("\n", "\r", "'")):
    sys.exit("unsafe workspace path")
fd = os.open(ws / ".quant-assembly.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
os.set_inheritable(fd, True)
for name in ("harness", "harness/.versions", ".quant-releases", "claude-config", "scripts"):
    path = ws / name
    if path.is_symlink() or (path.exists() and (not path.is_dir()
            or path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o022)):
        sys.exit(f"unsafe assembly directory: {path}")
versions = ws / "harness/.versions"
if versions.exists() and any(p.is_symlink() or not p.is_dir()
        or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o022
        for p in versions.iterdir()):
    sys.exit("unsafe component version directory")
os.execv(bash, [bash, script, str(ws), source, "--locked"])
LOCK
fi

umask 022
COMPONENTS_FILE="${HARNESS_ROOT}/harness/daemon/_COMPONENTS"
COMPONENTS_ROOT="${WORKSPACES_DIR}/harness"
mkdir -p "$WORKSPACES_DIR/.quant-releases"
STAGE="$(mktemp -d "$WORKSPACES_DIR/.quant-releases/release.XXXXXXXX")"
trap 'if [[ ! "$STAGE" -ef "$WORKSPACES_DIR/.quant-current" ]]; then chmod -R u+w "$STAGE" && rm -rf "$STAGE"; fi' EXIT
PLUGINS_CONF="$STAGE/plugins.conf"
COMPONENTS_STATUS="$STAGE/harness-components.json"

keep_versions=3

log() { printf '[harness] %s\n' "$*" >&2; }
warn() { printf '[harness] warn: %s\n' "$*" >&2; }

mkdir -p "$COMPONENTS_ROOT"

# Prefer a peeled tag. A checkout must match the resolved commit, including
# when a remote branch moves between ls-remote and clone.
resolve_sha() {
  local repo="$1" ref="$2"
  git ls-remote "$repo" "$ref" "$ref^{}" 2>/dev/null \
    | awk 'NF >= 2 && $1 !~ /^#/ { if (!id || $2 ~ /\^\{\}$/) id=$1 } END { print id }'
}

# clone_version does a shallow clone into .versions/<name>/<sha>/. The clone
# runs into a temporary sibling first so a partial clone is never visible at
# the final path. Callers check for an existing checkout before calling.
clone_version() {
  local name="$1" repo="$2" ref="$3" sha="$4" version="$5"
  local dest="${COMPONENTS_ROOT}/.versions/${name}/$version"
  local tmp="${dest}.tmp"
  # The caller has already rejected this cache entry. An interrupted build
  # can leave a checkout without its completion marker. Protect the live one.
  if [[ -e "$dest" || -L "$dest" ]]; then
    if [[ -L "$dest" || "$dest" -ef "$COMPONENTS_ROOT/$name" ]]; then
      return 1
    fi
    rm -rf "$dest" || return 1
  fi
  rm -rf "$tmp" || return 1
  mkdir -p "$(dirname "$dest")" || return 1
  if ! git clone --depth 1 --branch "$ref" "$repo" "$tmp" >/dev/null 2>&1; then
    rm -rf "$tmp"
    return 1
  fi
  if [[ "$(git -C "$tmp" rev-parse HEAD)" != "$sha" ]]; then
    rm -rf "$tmp"
    return 1
  fi
  # A rebuild at the same SHA must never remove an active checkout.
  if [[ -e "$dest" || -L "$dest" ]]; then
    rm -rf "$tmp"
    return 1
  fi
  mv "$tmp" "$dest"
}

# switch_link points link at a relative target with a rename so readers never
# see a missing or half-written symlink. A trailing slash on the target keeps
# `ls -la` printing `<name> -> .versions/<name>/<sha>/`.
switch_link() {
  local link="$1" target="$2"
  local tmp="${link}.tmp"
  rm -f "$tmp"
  ln -s "$target" "$tmp"
  # GNU mv replaces a destination symlink with -T; BSD mv (macOS) has no -T
  # and a bare -f would move the tmp link *into* the directory the old symlink
  # points at. -h says "do not follow the destination symlink", which replaces
  # the link itself on both.
  if mv -Tf "$tmp" "$link" 2>/dev/null; then
    return 0
  fi
  mv -fh "$tmp" "$link"
}

# atomic_write reads stdin and replaces path in one rename.
atomic_write() {
  local path="$1"
  mkdir -p "$(dirname "$path")"
  local tmp
  tmp="$(mktemp "$path.XXXXXXXX")"
  cat > "$tmp"
  mv -f "$tmp" "$path"
}

# json_escape escapes a string for embedding inside a JSON string literal.
json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  printf '%s' "$s"
}

# record_component appends one ComponentStatus object to COMPONENT_STATUSES.
# Field names match the daemon's harness.ComponentStatus so it can unmarshal the
# file directly. sync_status "ok" means the component assembled (its live link
# points at a real checkout); "degraded" means it did not. error is a human
# reason for degraded. Empty sha/plugin/error are omitted rather than sent as
# empty strings.
COMPONENT_STATUSES=()
record_component() {
  local name="$1" sha="$2" sync_status="$3" err="$4" plugin="$5"
  local obj="{\"name\":\"$(json_escape "$name")\",\"sync_status\":\"$(json_escape "$sync_status")\""
  if [[ -n "$sha" ]]; then
    obj+=",\"sha\":\"$(json_escape "$sha")\""
  fi
  if [[ -n "$err" ]]; then
    obj+=",\"error\":\"$(json_escape "$err")\""
  fi
  if [[ -n "$plugin" ]]; then
    obj+=",\"plugin\":\"$(json_escape "$plugin")\""
  fi
  obj+="}"
  COMPONENT_STATUSES+=("$obj")
}

# write_component_statuses dumps COMPONENT_STATUSES as a JSON array.
write_component_statuses() {
  local out='['
  local sep='' entry
  for entry in "${COMPONENT_STATUSES[@]+"${COMPONENT_STATUSES[@]}"}"; do
    out+="${sep}${entry}"
    sep=','
  done
  out+=']'
  printf '%s\n' "$out" | atomic_write "$COMPONENTS_STATUS"
}

# prune_old_versions drops stale checkouts under .versions/<name>/ so a
# long-lived profile does not accumulate one shallow clone per historical SHA.
# The directory the live symlink points at is never removed, and neither are
# *.tmp siblings, which are in-progress clones. Call it only after every live
# link has been re-asserted, so "prune candidate" cannot be the live one.
prune_old_versions() {
  local vroot="${COMPONENTS_ROOT}/.versions"
  if [[ ! -d "$vroot" ]]; then
    return 0
  fi

  python3 -I - "$vroot" "$keep_versions" <<'PRUNE'
import re, shutil, sys
from pathlib import Path
versions, keep = Path(sys.argv[1]), int(sys.argv[2])
for directory in versions.iterdir():
    if directory.is_symlink() or not directory.is_dir():
        continue
    live = (versions.parent / directory.name).resolve()
    entries = (p for p in directory.iterdir() if not p.is_symlink() and p.is_dir()
               and re.fullmatch(r"[0-9a-f]{40,64}(?:\.[0-9a-f]{64})?", p.name)
               and p.resolve() != live)
    for old in sorted(entries, key=lambda p: p.stat().st_mtime_ns, reverse=True)[keep:]:
        shutil.rmtree(old)
PRUNE
}

PLUGIN_DIRS=()

# The row format has one parser: scripts/component-rows.sh. It used to be
# split here, in scripts/verify.sh §5 and in .github/workflows/ci.yml -- three
# copies that agreed until they did not, and the disagreement drops a component
# silently. `-` means empty and build-cmd may itself contain `|`; that shape is
# the parser's business now, not three callers'.
ROW_PARSER="${HARNESS_ROOT}/scripts/component-rows.sh"
if [[ ! -f "$ROW_PARSER" ]]; then
  echo "daemon-harness: required file missing: $ROW_PARSER" >&2
  exit 1
fi

if [[ -L "$COMPONENTS_FILE" || -L "$ROW_PARSER" ]]; then
  echo "unsafe component configuration" >&2
  exit 1
fi
if [[ -f "$COMPONENTS_FILE" ]]; then
  # Read the parse first and honour its exit status. `while … done < <(parser)`
  # swallows a non-zero exit: the loop just sees EOF and finishes cleanly, so a
  # malformed row used to truncate the component list at that point and the run
  # still reported success -- strictly worse than the old warn-and-skip. A row
  # the parser refuses is a row the daemon must not silently lose.
  ROW_TMP="$(mktemp)"
  if ! "$ROW_PARSER" "$COMPONENTS_FILE" > "$ROW_TMP"; then
    rm -f "$ROW_TMP"
    echo "daemon-harness: _COMPONENTS has a malformed row; refusing to assemble a partial component set" >&2
    exit 1
  fi
  while IFS= read -r row; do
    # Bash collapses adjacent IFS whitespace. Split exactly four tabs,
    # preserving the empty plugin field and any tabs in the command.
    name=${row%%$'\t'*}; row=${row#*$'\t'}
    repo=${row%%$'\t'*}; row=${row#*$'\t'}
    ref=${row%%$'\t'*}; row=${row#*$'\t'}
    plugin_subpath=${row%%$'\t'*}; build_cmd=${row#*$'\t'}
    [[ -z "${name// /}" ]] && continue
    if ! sha="$(resolve_sha "$repo" "$ref")" || [[ ! "$sha" =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]]; then
      warn "component ${name}: cannot resolve component ref; skipping"
      record_component "$name" "" "degraded" "cannot resolve component ref" ""
      continue
    fi

    version="$sha"
    dest="${COMPONENTS_ROOT}/.versions/${name}/$version"
    # Include the build recipe in the cache key for nonempty recipes.
    if [[ -n "$build_cmd" || ( "$dest" -ef "$COMPONENTS_ROOT/$name" && ! -f "$dest/.git/quant-built" ) ]]; then
      version="$sha.$(printf '%s' "$build_cmd" | python3 -I -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())')"
      dest="${COMPONENTS_ROOT}/.versions/${name}/$version"
    fi
    if [[ -L "$dest" || -L "$dest/.git" || -L "$dest/.git/quant-built" ]]; then
      echo "unsafe component symlink: $dest" >&2
      exit 1
    fi
    if [[ -d "$dest/.git" && -f "$dest/.git/quant-built" ]] &&
       [[ "$(git -C "$dest" rev-parse HEAD)" == "$sha" ]] &&
       [[ "$(cat "$dest/.git/quant-built")" == "$build_cmd" ]]; then
      # Already assembled at this commit: skip clone and build entirely.
      # This is the idempotent no-op path.
      :
    else
      if ! clone_version "$name" "$repo" "$ref" "$sha" "$version"; then
        warn "component ${name}: clone failed; skipping"
        record_component "$name" "$sha" "degraded" "clone failed" ""
        continue
      fi
      # Build only on a fresh checkout. No hard `timeout` wrapper here: it is
      # absent from stock macOS, and the daemon already bounds the whole setup
      # run (defaultSetupTimeout). A failed build removes the version dir so
      # "directory exists" always means "fully assembled", and the next tick
      # retries.
      if [[ -n "$build_cmd" ]]; then
        if ! (cd "$dest" && bash -c "$build_cmd"); then
          warn "component ${name}: build failed; removing ${sha}; skipping"
          record_component "$name" "$sha" "degraded" "build failed" ""
          rm -rf "$dest"
          continue
        fi
      fi
      [[ -d "$dest/.git" && ! -L "$dest/.git" && ! -L "$dest/.git/quant-built" ]] || exit 1
      printf '%s' "$build_cmd" > "$dest/.git/quant-built"
    fi

    # Re-assert the live link even on the skip path so a crash between clone
    # and link is healed on the next run.
    switch_link "${COMPONENTS_ROOT}/${name}" ".versions/${name}/$version/"

    if [[ -n "$plugin_subpath" ]]; then
      plugin_path="${COMPONENTS_ROOT}/${name}/${plugin_subpath}"
      if [[ -d "$plugin_path" ]] && python3 -I -c '
from pathlib import Path
import sys
sys.exit(0 if Path(sys.argv[1]).resolve().is_relative_to(Path(sys.argv[2]).resolve()) else 1)
' "$plugin_path" "$dest"; then
        PLUGIN_DIRS+=("$plugin_path")
      else
        warn "component ${name}: plugin subpath ${plugin_subpath} missing; skipping"
        # The component itself assembled, so it is still "ok"; it just
        # contributes no plugin. Clear the field so the status file does not
        # claim a directory that is absent from plugins.conf.
        plugin_subpath=""
      fi
    fi

    record_component "$name" "$sha" "ok" "" "$plugin_subpath"
    log "component ${name} ready at ${sha}"
  done < "$ROW_TMP"
  rm -f "$ROW_TMP"
else
  log "no _COMPONENTS file; assembling nothing"
fi

# Every live link is re-asserted by now, so retention can run unconditionally —
# including when _COMPONENTS is absent and the trees are left over from a
# previous harness revision.
prune_old_versions

# Per-component results, for the daemon to fold into harness-status.json. This
# is the machine-readable counterpart of the warn/log lines above, so a reader
# can see which components assembled and at which SHA without scraping setup
# output. Write it atomically like plugins.conf.
write_component_statuses

# plugins.conf is consumed by the daemon and forwarded to claude as
# --plugin-dir entries. Entries point through the component symlink so a SHA
# switch is picked up without rewriting this file. Write it atomically so a
# concurrent read never sees a partial list.
{
  echo "# Generated by harness setup. One plugin directory per line."
  for dir in "${PLUGIN_DIRS[@]+"${PLUGIN_DIRS[@]}"}"; do
    echo "$dir"
  done
} | atomic_write "$PLUGINS_CONF"

# Stage all executable trees and generated configuration together. Cron
# must use the operator-owned checkout, never the agent-facing trampolines.
python3 -I - "$HARNESS_ROOT" "$WORKSPACES_DIR" "$STAGE" <<'PUBLISH'
import json, os, shlex, shutil, sys, tempfile
from pathlib import Path

source, ws, stage = map(Path, sys.argv[1:])
trees = ("bin", "hooks", "schemas", "prompts", "tools", "gates", "rules", "templates", "agents")
manifest = list(trees) + ["dqc-lib", "scripts/sync-agents.py", "plugins.conf",
    "harness-components.json", "claude-config/CLAUDE.md", "claude-config/settings.json",
    "harness-env.sh", "quant-context.env"]
current = ws / ".quant-current"
# A dangling link is replaceable, but never follow an existing release
# outside the installation. Leave the old pointer in place until commit.
if current.exists():
    if not current.is_symlink():
        sys.exit("occupied current release pointer")
    if current.resolve().parent != stage.parent.resolve() or not current.is_dir():
        sys.exit("invalid current release pointer")
for name in manifest:
    dest = ws / name
    if dest.is_symlink() and os.readlink(dest) != str(current / name):
        sys.exit(f"unsafe destination: {dest}")

for name in (*trees, "dqc"):
    src = source / name
    if src.is_symlink() or any(p.is_symlink() for p in src.rglob("*")):
        sys.exit(f"symlink in executable source tree: {name}")
    shutil.copytree(src, stage / ("dqc-lib/dqc" if name == "dqc" else name),
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
for role in (stage / "agents").iterdir():
    if role.is_dir():
        for required in ("agent.yaml", "contract.yaml", "instructions.md"):
            if not (role / required).is_file():
                sys.exit(f"incomplete agent: {role.name}/{required}")
for name in ("scripts/sync-agents.py", "claude-config/CLAUDE.md", "harness-env.sh"):
    src = source / {"harness-env.sh": "harness/daemon/env",
                    "claude-config/CLAUDE.md": "harness/daemon/CLAUDE.md"}.get(name, name)
    if src.is_symlink():
        sys.exit(f"linked source: {src}")
    (stage / name).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, stage / name)
for name in ("ctx", "mention", "post-comment", "orch-reconcile", "plan-intake",
             "gate-bypass", "prod-approve", "third-party-review", "mc",
             "acceptance-verdict", "dqc-dispatch", "dqc-refetch"):
    (stage / "bin" / name).chmod(0o755)
for name in ("guard-mention.sh", "require-context.sh", "guard-command.py"):
    (stage / "hooks" / name).chmod(0o755)
for path in [stage / "tools/trace_writer.py", *(stage / "gates").glob("*.py")]:
    path.chmod(0o755)

settings_path = source / "harness/daemon/settings.json"
if settings_path.is_symlink():
    sys.exit("linked settings")
settings = json.loads(settings_path.read_text())
for groups in settings["hooks"].values():
    for group in groups:
        for hook in group["hooks"]:
            hook["command"] = hook["command"].replace("@HOOKS_DIR@", shlex.quote(str(ws / "hooks")))
(stage / "claude-config/settings.json").write_text(json.dumps(settings, indent=2) + "\n")
paths = dict(CONTEXT_DIR="issue-context", BIN="bin", HOOKS="hooks",
             SCHEMA="schemas/issue-context.schema.json", TOOLS="tools", GATE="gates",
             PROMPTS="prompts", RULES="rules", TEMPLATES="templates")
candidate = os.environ.get("MULTICA_BIN") or shutil.which("multica")
cli = ""
if candidate:
    try:
        binary = Path(candidate).resolve(strict=True)
        if (not binary.is_file() or not os.access(binary, os.X_OK)
                or binary.stat().st_mode & 0o022 or ws.resolve() in binary.parents
                or any(c in str(binary) for c in ("'", "\n", "\r"))):
            raise ValueError("unsafe executable")
        cli = str(binary)
    except (OSError, RuntimeError, ValueError):
        print("[harness] warn: MULTICA_BIN rejected, expected a trusted executable "
              "outside the workspace", file=sys.stderr)
if not cli:
    print("[harness] WARNING: MULTICA_BIN unavailable. Managed Multica operations "
          "will fail until a trusted CLI is installed and setup reruns.", file=sys.stderr)
with (stage / "quant-context.env").open("w") as out:
    for key, path in paths.items():
        print(f"QUANT_{key}='{ws / path}'", file=out)
    print(f"MULTICA_BIN='{cli}'", file=out)

# Never edit a published release. Preserve execute bits, remove all writes.
for path in stage.rglob("*"):
    path.chmod(0o555 if path.is_dir() or path.stat().st_mode & 0o111 else 0o444)
stage.chmod(0o555)

def inventory(root):
    return {p.relative_to(root): (p.lstat().st_mode, p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*") if "__pycache__" not in p.parts}

def discard(root):
    root.chmod(0o700)
    for folder in root.rglob("*"):
        if folder.is_dir() and not folder.is_symlink():
            folder.chmod(0o700)
    shutil.rmtree(root)

# Only the first migration from legacy copies needs per-path changes.
# Preserve those originals for rollback. All later upgrades use one replace.
with tempfile.TemporaryDirectory(dir=stage.parent) as tmp:
    undo = []
    backup = None
    try:
        for name in manifest:
            dest = ws / name
            if dest.is_symlink():
                continue
            dest.parent.mkdir(exist_ok=True)
            old = None
            if dest.exists():
                if backup is None:
                    backup = Path(tempfile.mkdtemp(prefix="legacy.", dir=stage.parent))
                old = backup / name
                old.parent.mkdir(parents=True, exist_ok=True)
                dest.rename(old)
            undo.append((dest, old))
            dest.symlink_to(current / name)
        if (current.is_dir() and not any(p.is_symlink() for p in current.rglob("*"))
                and inventory(stage) == inventory(current)):
            discard(stage)
        else:
            pointer = Path(tmp) / "current"
            pointer.symlink_to(stage)
            os.replace(pointer, current)
    except BaseException:
        for dest, old in reversed(undo):
            dest.unlink(missing_ok=True)
            if old:
                old.rename(dest)
        raise

# Cleanup runs only after successful publication, under the assembly lock.
# Never roll back a committed pointer on a cleanup failure.
keep_releases = 3  # current plus the two most recent inactive releases
try:
    if backup is not None:
        discard(backup)
    live = current.resolve(strict=True)
    inactive = [p for p in stage.parent.glob("release.*")
                if not p.is_symlink() and p.is_dir() and not p.samefile(live)]
    inactive.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for stale in inactive[keep_releases - 1:]:
        discard(stale)
except OSError as exc:
    print(f"[harness] warn: release cleanup failed: {exc}", file=sys.stderr)
PUBLISH
trap - EXIT
log "assembly complete: ${#PLUGIN_DIRS[@]} plugin dir(s)"
