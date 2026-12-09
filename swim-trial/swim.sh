#!/bin/sh
# Run one step of the FAA terminal-track trial. README.md beside this file explains it.
#
#   swim.sh setup                 make the working folder: environment, certificates, scds.env
#   swim.sh record [--hours 48]   record until Ctrl-C or the time is up
#   swim.sh summary               count what was recorded
#   swim.sh match                 compare with the logged NOPD flights
#   swim.sh trust                 rebuild the certificate folder
#   swim.sh dry-run               run the whole pipeline on a made-up recording
#   swim.sh check-tls             check that a wrong server certificate is refused
#
# Everything this writes (the password file, certificates, recordings) goes to the working
# folder, which is kept out of git and out of iCloud: data.nosync/swim-trial at the top of
# the repository, or the folder SWIM_TRIAL_DIR names.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
if [ -f "$here/src/droneradar/swim.py" ]; then
  # A standalone copy: this folder carries its own copy of the code and is the working folder.
  code="$here/src"
  work="$here"
else
  code="$here/../src"
  work="${SWIM_TRIAL_DIR:-$here/../data.nosync/swim-trial}"
fi
umask 077
mkdir -p "$work"
cd "$work"
export PYTHONPATH="$code"

if [ "${1:-}" = setup ]; then
  # SWIM_PYTHON names another Python 3.11 or later where python3 is older.
  [ -x venv/bin/python ] || "${SWIM_PYTHON:-python3}" -m venv venv
  ./venv/bin/python -m pip install --quiet "solace-pubsubplus>=1.12,<2"
  ./venv/bin/python -m droneradar.swim --trust trust trust
  if [ ! -e scds.env ]; then
    cp "$here/scds.env.example" scds.env
    chmod 600 scds.env
    echo "swim: made $work/scds.env; fill it in from the FAA's approval email (see README.md)"
  fi
  exit 0
fi
if [ ! -x venv/bin/python ]; then
  echo "swim: no environment in $work; run '$0 setup' first" >&2
  exit 2
fi
case "${1:-}" in
  dry-run)
    exec ./venv/bin/python "$here/checks/dry_run.py"
    ;;
  check-tls)
    exec sh "$here/checks/tls_check.sh" "$work/venv/bin/python"
    ;;
  record)
    # Keep a Mac from idle-sleeping while this runs. Closing the lid still sleeps it.
    if command -v caffeinate >/dev/null 2>&1; then
      caffeinate -i -w $$ &
    fi
    ;;
esac
exec ./venv/bin/python -m droneradar.swim --out tais --trust trust "$@"
