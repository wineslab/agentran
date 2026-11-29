#!/bin/bash
# Creates the UE network namespace and runs srsUE. Traffic is started separately with `docker exec`.
set -e
ip netns add ue1 2>/dev/null || true
export LD_LIBRARY_PATH=${SRSRAN_BUILD}/lib/src/phy/rf:${LD_LIBRARY_PATH}
exec ${SRSRAN_BUILD}/srsue/src/srsue /configs/ue_zmq.conf "$@"
