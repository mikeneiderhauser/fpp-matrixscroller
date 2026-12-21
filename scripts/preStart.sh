#!/bin/bash
# Called by FPP before fppd starts. Rebuild the auto colour helper only when
# it's missing (e.g. an SD image cloned from another architecture); FPP's own
# updates rebuild every plugin with a Makefile. A failed build only leaves Auto
# Color on each panel's own colour.

PLUGIN_DIR=$(cd "$(dirname "$0")/.." && pwd)
if [ ! -f "$PLUGIN_DIR/libfpp-matrixscroller.so" ]; then
    echo "fpp-matrixscroller: auto colour helper missing, rebuilding"
    make -C "$PLUGIN_DIR" "SRCDIR=${SRCDIR:-/opt/fpp/src}" || echo "fpp-matrixscroller: auto colour helper didn't build"
fi
exit 0
