#!/usr/bin/env bash
# Downloads one Geofabrik extract, resuming where a dropped connection left
# off, and checks it against Geofabrik's published .md5 before accepting it.
#
# Usage: download_extract.sh URL OUT
#
# Why: on 2026-12-15 Geofabrik answered 502/503 for minutes at a time and cut
# long downloads every ~15 minutes ("unexpected eof", "connection reset").
# `curl --retry` started each retry from byte zero, so a file that takes
# longer than ~15 minutes to download could never finish, and three parts of
# run #20 failed. Here every retry continues the partial file (curl -C -),
# waiting a little longer each time, and the checksum catches a file that
# changed on the server between two pieces (Geofabrik updates daily).
#
# DOWNLOAD_TRIES (default 12) and DOWNLOAD_BACKOFF_SECONDS (default 30: the
# wait grows by this much per try, capped at 10x) exist for the tests.

set -euo pipefail

url="$1"
out="$2"
tries="${DOWNLOAD_TRIES:-12}"
backoff="${DOWNLOAD_BACKOFF_SECONDS:-30}"

expected_md5() {
  curl -sSL --fail --retry 5 --retry-delay 10 --retry-all-errors "$url.md5" | awk '{print $1}'
}

verified() {
  [ -s "$out" ] || return 1
  local expected actual
  if ! expected="$(expected_md5)" || [ -z "$expected" ]; then
    echo "::warning::Couldn't fetch $url.md5; keeping the download unchecked."
    return 0
  fi
  actual="$(md5sum "$out" | awk '{print $1}')"
  if [ "$expected" = "$actual" ]; then
    return 0
  fi
  echo "Checksum mismatch for $url (the file may have changed on the server); starting it again."
  rm -f "$out"
  return 1
}

rm -f "$out"
for try in $(seq 1 "$tries"); do
  status=0
  # --speed-limit/--speed-time give up on a connection that has stalled
  # rather than closed, so the loop can resume it.
  curl -sSL --fail --connect-timeout 30 --speed-limit 1024 --speed-time 120 \
    -C - -o "$out" "$url" || status=$?

  if [ "$status" = 0 ] || [ "$status" = 33 ] || [ "$status" = 36 ]; then
    # 33/36: the server wouldn't resume (it may already have sent it all).
    if verified; then
      exit 0
    fi
    [ "$status" = 0 ] || rm -f "$out"
  fi

  if [ "$try" -lt "$tries" ]; then
    have=$(stat -c %s "$out" 2>/dev/null || echo 0)
    wait=$(( backoff * (try < 10 ? try : 10) ))
    echo "Download of $url stopped (curl exit $status, try $try of $tries, $have bytes so far); continuing in ${wait} s."
    sleep "$wait"
  fi
done

echo "::error::Gave up downloading $url after $tries tries."
exit 1
