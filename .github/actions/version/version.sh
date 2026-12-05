#!/usr/bin/env bash
# Resolves this run's Gizlet Store version from the top-level `version` in
# ./gizlet.toml. See action.yml. Runs on Linux, macOS and Windows (Git Bash),
# with nothing beyond bash and coreutils.
set -euo pipefail

manifest=gizlet.toml

fail() {
  echo "::error file=$manifest::$1"
  exit 1
}

# Sets version, quote, line_number, prefix and suffix from the first
# `version = "..."` line before any table header.
read_version() {
  local pattern line text number=0
  pattern="^([[:space:]]*version[[:space:]]*=[[:space:]]*)(\"([^\"]*)\"|'([^']*)')([[:space:]]*(#.*)?)\$"
  version='' quote='' line_number=0 prefix='' suffix=''
  while IFS= read -r line || [[ -n $line ]]; do
    number=$((number + 1))
    text=${line%$'\r'}
    if [[ $text =~ ^[[:space:]]*\[ ]]; then
      break
    fi
    if [[ $text =~ $pattern ]]; then
      if [[ ${BASH_REMATCH[2]} == \"* ]]; then
        quote='"' version=${BASH_REMATCH[3]}
      else
        quote="'" version=${BASH_REMATCH[4]}
      fi
      prefix=${BASH_REMATCH[1]}
      suffix=${BASH_REMATCH[5]}${line:${#text}}
      line_number=$number
      return 0
    fi
  done < "$manifest"
  return 1
}

[[ -f $manifest ]] || fail "gizlet.toml is missing from the repository root."
read_version || fail "gizlet.toml has no top-level version = \"X.Y.Z\" line."
base=$version

if [[ $base == *[-+]* ]]; then
  fail "version \"$base\" has a suffix. Write the plain version, such as 0.2.0: CI adds -dev.N to development releases."
fi
if ! [[ $base =~ ^[0-9][0-9A-Za-z.]{0,47}$ ]]; then
  fail "version \"$base\" must start with a digit and contain only letters, digits and dots, such as 0.2.0."
fi

ref_type=${GITHUB_REF_TYPE:-}
ref_name=${GITHUB_REF_NAME:-}
if [[ $ref_type == tag && $ref_name == v* ]]; then
  # A v* tag releases exactly what it names: v<version> is the stable
  # release, and an existing v<version>-dev.N tag can be indexed again.
  build=${ref_name#"v$base-dev."}
  if [[ $ref_name == "v$base" ]]; then
    resolved=$base channel=stable
  elif [[ $ref_name == "v$base-dev."* && $build =~ ^[0-9]+$ ]]; then
    resolved=${ref_name#v} channel=dev
  else
    fail "Tag $ref_name does not match version $base in gizlet.toml. Tag v$base to release this commit."
  fi
else
  run=${GITHUB_RUN_NUMBER:-}
  [[ $run =~ ^[0-9]+$ ]] || fail "GITHUB_RUN_NUMBER is not set."
  resolved=$base-dev.$run channel=dev
fi

if [[ $resolved != "$base" ]]; then
  # Rewrite only the version value on the runner; every other byte stays.
  # The change is never committed.
  updated=$prefix$quote$resolved$quote$suffix
  ending=$'\n'
  if (( line_number > $(wc -l < "$manifest") )); then
    ending=''
  fi
  scratch="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/gizlet-version.$$.toml"
  {
    if (( line_number > 1 )); then
      head -n "$((line_number - 1))" "$manifest"
    fi
    printf '%s%s' "$updated" "$ending"
    tail -n "+$((line_number + 1))" "$manifest"
  } > "$scratch"
  cat "$scratch" > "$manifest"
  rm -f "$scratch"
  read_version && [[ $version == "$resolved" ]] || fail "Could not write version $resolved to gizlet.toml."
fi

echo "::notice title=Gizlet version::$resolved ($channel)"
if [[ -n ${GITHUB_OUTPUT:-} ]]; then
  {
    echo "version=$resolved"
    echo "tag=v$resolved"
    echo "channel=$channel"
  } >> "$GITHUB_OUTPUT"
fi
