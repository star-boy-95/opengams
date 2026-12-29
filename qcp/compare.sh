for v in base after; do
  free -g
  uptime
  export PYTHONPATH=$ROOT
  if [ "$v" = base ]; then export PYTHONPATH=$A/base; fi
  venv/bin/python full.py hw9-1.gms > "$v-full.log" 2>&1
  tail -3 "$v-full.log" >> "$W/REPORT-A.md"
done
