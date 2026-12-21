#!/bin/bash
# fpp-matrixscroller callbacks
#
# The plugin needs no playlist or media callbacks (its daemon polls FPP), but
# FPP only registers a plugin's commands/descriptions.json at install time,
# without an fppd restart, when the plugin has a callbacks script declaring at
# least one callback type. The daemon is started and stopped by
# scripts/postStart.sh and scripts/preStop.sh.
#
# With the auto colour helper built (libfpp-matrixscroller.so), declare "c++" so
# fppd loads it. Without it (the build failed), declare "lifecycle" and do
# nothing with it: fppd would otherwise warn that it can't load the plugin. A
# script callback type would stop fppd loading the library, so it's one or the
# other.

case "$1" in
    --list)
        if [ -f "$(dirname "$0")/libfpp-matrixscroller.so" ]; then
            echo "c++"
        else
            echo "lifecycle"
        fi
        ;;
esac
exit 0
