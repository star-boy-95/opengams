#!/bin/sh
# Compile only the three supplied double precision kernels, outside git.
set -eu
source_dir=${1:?Supply the SVML linux/avx512 directory}
out=${OPENGAMS_SVML_DIR:?Choose an absolute output directory}
case "$out" in
    /*) ;;
    *) echo "OPENGAMS_SVML_DIR must be absolute" >&2; exit 1 ;;
esac
mkdir -p "$out"
cc -O3 -mavx512f -fPIC -c "$(dirname "$0")/vector_math.c" -o "$out/vector_math.o"
for fn in pow exp log; do
    cc -fPIC -c "$source_dir/svml_z0_${fn}_d_ha.s" -o "$out/${fn}_d_ha.o"
done
ar rcs "$out/libopengams_svml.a" "$out/vector_math.o" "$out/pow_d_ha.o" "$out/exp_d_ha.o" "$out/log_d_ha.o"
