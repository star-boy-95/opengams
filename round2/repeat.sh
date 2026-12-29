#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 TMPDIR="$PWD"
ulimit -v 1900000
root=$PWD
work=$(mktemp -d "$root/repeat.XXXXXX")
echo "$work"
cp -r tool *.py collect.log pairs mark SIGASUS GGM COALMOD-World_v2.0 prosumage SIGASUS.json GGM.json COALMOD-World_v2.0.json prosumage.json "$work/"
cd "$work"
sed -i "s@'../refgams/manifest.json'@'../../refgams/manifest.json'@;s@base.parent/'refgams'@base.parent.parent/'refgams'@" listings.py
for job in listings models confirm excel totals probes knap checks diagnostic alt verify table large adapt inspect_coal coalcheck coal; do
  if [ "$(free -g | awk '/^Mem:/{print $7}')" -lt 2 ]; then echo "Insufficient memory"; exit 1; fi
  py=$root/.venv/bin/python
  case "$job" in confirm|checks|diagnostic|alt|verify|coalcheck) py=$root/clean/bin/python;; esac
  nice -n 10 "$py" -u "$job.py" > "$job.log" 2>&1 || { echo "Inspect $job.log"; if [ "$job" != coal ]; then exit 1; fi; }
  case "$job" in probes|knap) nice -n 10 "$root/clean/bin/python" "$job.py" > "clean$job.log";; esac
done
cat totals.log
