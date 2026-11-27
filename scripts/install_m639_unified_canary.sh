#!/bin/bash
# One NEW launchd service on 127.0.0.1:4294; leaves the 4181 tunnel alone.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
LABEL='com.lanjing.crm.unified-canary'
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$ROOT/server/data"

if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1;then
  echo 'M6-39 canary already registered; refusing duplicate bootstrap' >&2
  exit 65
fi
if [[ -e "$PLIST" ]];then
  echo 'M6-39 canary LaunchAgent already exists; not overwriting' >&2
  exit 65
fi

"$ROOT/.venv/bin/python" - "$PLIST" "$ROOT" "$LABEL" <<'PY'
import pathlib,plistlib,sys
output,root,label=sys.argv[1:]
root=pathlib.Path(root)
doc={"Label":label,"ProgramArguments":["/bin/bash",str(root/"scripts/start_m639_unified_canary.sh")],
     "WorkingDirectory":str(root),"RunAtLoad":True,
     "KeepAlive":{"SuccessfulExit":False},
     "StandardOutPath":str(root/"server/data/launchd-m639-unified-canary.out.log"),
     "StandardErrorPath":str(root/"server/data/launchd-m639-unified-canary.err.log")}
with open(output,"wb") as fp:plistlib.dump(doc,fp)
pathlib.Path(output).chmod(0o600)
print('Wrote separate local-only LaunchAgent (no credentials embedded)')
PY

launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo 'M6-39 local-only canary installed at http://127.0.0.1:4294/'
echo 'Public 4181 auth gateway, 4180 Alex CRM, 4290 Iris CRM unchanged.'
