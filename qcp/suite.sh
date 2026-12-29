unset OPENGAMS_MANAGE_WB_DIR OPENGAMS_MANAGE_KIT_DIR
export PYTHONPATH=$PWD PYTHONHASHSEED=0
ulimit -v 3500000
for pattern in 'test_[a-l]*.py' 'test_m*.py' 'test_[n-z]*.py'; do
  free -g
  uptime
  "$P" -c 'import opengams;print(opengams.__file__)'
  time "$P" -m unittest discover -s tests -p "$pattern" -v
done
