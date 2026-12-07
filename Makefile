# make lint      Verilator -Wall over the RTL and the bound SVA checkers
# make test      pytest: register-map consistency + the full bring-up suite (cocotb + Verilator)
# make regress   every test on SEEDS seeds; writes results/regression.json, coverage, perf, soak
# make mutants   seeded-bug campaign (results/mutations.json)
# make synth     Yosys UltraScale+ out-of-context estimate (results/synthesis.json)
# make report    results/summary.md and figures
PY    ?= python3
SEEDS ?= 3
RTL   := rtl/nic_cdc.sv rtl/nic_eth_mac.sv rtl/nic_mdio.sv rtl/nic_pcie_cq.sv rtl/nic_pcie_dma.sv rtl/nic_top.sv

.PHONY: lint test regress mutants synth report all clean
lint:
	verilator --lint-only -Wall -Wno-DECLFILENAME -Wno-UNUSEDSIGNAL -Wno-SYNCASYNCNET --assert \
	  $(RTL) sva/nic_sva.sv --top-module nic_top
	@echo "lint clean"

test: lint
	$(PY) -m pytest -q

regress: lint
	$(PY) scripts/sim.py regress --seeds $(SEEDS)

mutants:
	$(PY) scripts/mutation_test.py

synth:
	$(PY) scripts/synth.py

report:
	$(PY) scripts/report.py

all: regress synth mutants report

clean:
	rm -rf sim_build .pytest_cache
