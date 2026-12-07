#!/usr/bin/env bash
# PCIe side of board bring-up for the mini NIC (vendor 10ee, device 9038).
#
# NOT RUN ON HARDWARE. This repository is verified in simulation only; this
# script is the checklist the simulation tests mirror, written for a real board.
#
#   sudo host/bringup.sh            find the card, check the link, enable it, run the MMIO checks
#   sudo host/bringup.sh --rescan   remove + rescan first (after reprogramming the FPGA)
set -euo pipefail
VID=10ee; DID=9038
cd "$(dirname "$0")"

if [[ "${1:-}" == "--rescan" ]]; then
  for d in $(lspci -D -d ${VID}:${DID} | awk '{print $1}'); do echo 1 > /sys/bus/pci/devices/$d/remove; done
  echo 1 > /sys/bus/pci/rescan
fi

BDF=$(lspci -D -d ${VID}:${DID} | awk 'NR==1{print $1}')
if [[ -z "$BDF" ]]; then
  echo "no ${VID}:${DID} on the bus. Check: bitstream loaded before the host enumerated (or --rescan),"
  echo "PERST# wiring, refclk, and 'dmesg | grep -i pci' for training errors."
  exit 1
fi
echo "found $BDF"

# link: what was negotiated against what both ends can do
lspci -s "$BDF" -vv | grep -E "LnkCap:|LnkSta:" | sed 's/^\s*/  /' || true
SPEED=$(cat /sys/bus/pci/devices/$BDF/current_link_speed); WIDTH=$(cat /sys/bus/pci/devices/$BDF/current_link_width)
MSPEED=$(cat /sys/bus/pci/devices/$BDF/max_link_speed);    MWIDTH=$(cat /sys/bus/pci/devices/$BDF/max_link_width)
echo "link: $SPEED x$WIDTH (device max $MSPEED x$MWIDTH)"
if [[ "$WIDTH" != "$MWIDTH" || "$SPEED" != "$MSPEED" ]]; then
  echo "WARNING: link trained below what the device supports (slot, lane wiring, refclk, signal integrity)"
fi

# BAR0 must be 4 KB, 32-bit, non-prefetchable
lspci -s "$BDF" -vv | grep -E "Region 0" | sed 's/^\s*/  /' || true

# AER status before we touch anything (correctable errors here point at signal integrity)
lspci -s "$BDF" -vv | grep -E "CESta|UESta" | sed 's/^\s*/  /' || true

# memory space + bus master (what pci_enable_device + pci_set_master do in a driver)
setpci -s "$BDF" COMMAND=0x0006:0x0006
echo "command register: $(setpci -s "$BDF" COMMAND)"

python3 ./nic_mmio.py "$BDF" info
python3 ./nic_mmio.py "$BDF" phy
python3 ./nic_mmio.py "$BDF" counters
