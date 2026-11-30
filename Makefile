# Browser-game red-team toolkit — fish farm
# ---------------------------------------------------------------------------
# The one thing this repo still does: run the fishing autofarm, which fills a
# few species, sells the whole catch in a single save, and keeps itself stocked.
#
# It also carries the two build steps the farm needs, because the game data
# tables are not redistributed:
#
#   make tables       carve the game PCK, then decode the item catalog
#   make autofarm     run the farm until stopped
#
# Everything runs through uv, so no venv or pip install is needed. The only
# external binary is Godot, and only for `make catalog`.
#
#   make help         list every target

SHELL := /bin/bash
.DEFAULT_GOAL := help

# --- config -----------------------------------------------------------------
PYTHON     ?= python3
UV         ?= uv
DEPS       := websockets

AUTOFARM   := tools/fish_autofarm.py
STATUS     := tools/farm_status.py
CARVER     := tools/carve_pck.py
TOKEN_JS   := tools/capture-session-token.js
TOKEN_CFG  := $(CURDIR)/out/.token-cfg.json

ROUNDS     ?= 0
MAX_SELLS  ?= 0
comma      := ,
PAGE       ?= p1
GAME_HOST  ?= $(shell grep -s '^GAME_HOST=' .env 2>/dev/null | cut -d= -f2- | tail -1)

# Bait is pure overhead: every coin bait accepts the same 77 "eat anything"
# fish, so only price matters. These are the plain 5c coin foods, cheapest-first
# in effect. Restock fills each to the server's 99-per-type cap in one save.
#   Onion 377913982  Leek 4110934775  Corn 2600026746  Apple 3898149272
BAIT       ?= 377913982,4110934775,2600026746,3898149272
STOCK      ?= Onion,Leek,Corn,Apple
BATCH      ?= 5
RESTOCK_QTY ?= 99

# uv invocation. `uv run --with` provisions the dependency in an ephemeral env,
# so this works on a clean checkout with only uv installed.
RUN := $(UV) run --quiet --with $(DEPS) $(PYTHON)

# Godot is needed only by `make catalog`. An explicit GODOT_BIN wins, otherwise
# fall back to whatever mise installed.
GODOT_BIN  ?=
TABLES_GODOT ?= $(if $(GODOT_BIN),$(GODOT_BIN),$(shell mise where godot 2>/dev/null)/Godot.app/Contents/MacOS/Godot)

PCK_FILE   ?=
PCK_URL    ?=
CARVE_FLAGS = $(if $(PCK_FILE),--pck-file "$(PCK_FILE)",) $(if $(PCK_URL),--pck-url "$(PCK_URL)",)

.PHONY: help deps check \
        token token-check \
        autofarm autofarm-run autofarm-stop autofarm-status autofarm-once \
        autofarm-dry autofarm-stock autofarm-restock autofarm-check \
        catalog tables tables-check tables-carve tables-catalog tables-discover \
        clean clean-payload

help: ## Show this help
	@echo "Browser-game red-team toolkit"
	@echo
	@echo "Usage: make <target>"
	@echo
	@grep -hE '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'
	@echo
	@echo "Variables:"
	@echo "  ROUNDS=$(ROUNDS)           fill+flush cycles for 'make autofarm' (0 = forever)"
	@echo "  MAX_SELLS=$(MAX_SELLS)        hard cap on sales (0 = none)"
	@echo "  BAIT=$(BAIT)"
	@echo "                    bait hashes, most preferred first"
	@echo "  BATCH=$(BATCH)             fish sold per save"
	@echo "  STOCK=$(STOCK)"
	@echo "                    baits kept topped up"
	@echo "  RESTOCK_QTY=$(RESTOCK_QTY)       units to buy per restock (<=99)"
	@echo "  GODOT_BIN=       Godot binary, only for 'make catalog'"
	@echo "  PCK_FILE=        local .pck to carve instead of downloading one"
	@echo "  GAME_HOST=       target origin, only for 'make token'"

# --- setup ------------------------------------------------------------------

deps: ## Provision the uv environment and smoke-test imports
	@$(RUN) -c "import websockets; print('websockets', websockets.__version__)"
	@$(RUN) -c "import sys; sys.path.insert(0,'tools'); import save_codec, load_codec, audit_forge; print('codecs OK')"

check: ## Syntax-check every Python module and the capture helper
	@$(PYTHON) -m py_compile tools/*.py && echo "python OK"
	@command -v node >/dev/null && node --check $(TOKEN_JS) && echo "node OK" || echo "node not installed; skipped"

# --- credentials ------------------------------------------------------------

token: ## Create a browser space, open the game, capture credentials into .env
	@command -v ego-browser >/dev/null || { \
		echo "ego-browser not found. Harvest the values by hand instead:"; \
		echo "  see the instructions at the top of .env.example"; exit 1; }
	@test -n "$(GAME_HOST)" -o -f .env || { \
		echo "No target origin. Set it once in .env:"; \
		echo "    GAME_HOST=https://example.com"; \
		echo "or for one run:  make token GAME_HOST=https://example.com"; exit 1; }
	@mkdir -p out
	@$(PYTHON) -c 'import json,sys; \
cfg={"out":sys.argv[1],"keepSpace":sys.argv[2]=="1"}; \
host=sys.argv[3]; \
cfg.__setitem__("gameUrl",host) if host else None; \
print(json.dumps(cfg))' "$(CURDIR)/.env" \
		'$(if $(filter 1 yes true,$(KEEP)),1,0)' '$(GAME_HOST)' > "$(TOKEN_CFG)"
	@chmod 600 "$(TOKEN_CFG)"
	@{ echo "globalThis.GAME_TOKEN_CONFIG='$(TOKEN_CFG)';"; cat $(TOKEN_JS); } \
		| ego-browser nodejs; status=$$?; rm -f "$(TOKEN_CFG)"; exit $$status

token-check: ## Verify .env credentials by logging in, without printing the token
	@$(RUN) tools/check_creds.py

# --- the farm ---------------------------------------------------------------

AUTOFARM_ALL := --bait $(BAIT) --batch $(BATCH) --restock \
	--restock-qty $(RESTOCK_QTY) --restock-bait "$(STOCK)"

autofarm: ## Best fish + batch sell + restock, until stopped (Ctrl-C to finish a save)
	$(RUN) $(AUTOFARM) $(AUTOFARM_ALL) --rounds $(ROUNDS) --max-sells $(MAX_SELLS)

autofarm-once: ## One bounded run (ROUNDS=n)
	$(RUN) $(AUTOFARM) $(AUTOFARM_ALL) --rounds $(or $(ROUNDS),10) \
		--max-sells $(MAX_SELLS)

autofarm-run: ## Run forever in the background, with a timestamped log
	@mkdir -p out/logs
	@running=$$(pgrep -f 'python3 .*tools/fish_autofarm.py' | wc -l | tr -d ' '); \
	if [ "$$running" -gt 0 ]; then \
		echo "!! a farm is already running ($$running process(es)); refusing to"; \
		echo "   start a second one. Two farms on one account kick each other"; \
		echo "   off with 'sessione sostituita' and neither makes progress."; \
		echo "   Use: make autofarm-stop   (or make autofarm-status to inspect)"; \
		exit 1; \
	fi
	@if [ -s out/logs/autofarm_run.log ]; then \
		mv out/logs/autofarm_run.log \
		   out/logs/autofarm_$$(date +%Y%m%d-%H%M%S).log; \
		echo "archived previous log"; \
	fi
	@PYTHONUNBUFFERED=1 nohup $(RUN) -u $(AUTOFARM) $(AUTOFARM_ALL) --rounds 0 \
		>> out/logs/autofarm_run.log 2>&1 &
	@sleep 3; pgrep -f 'python3 .*tools/fish_autofarm.py' >/dev/null \
		&& echo "started; make autofarm-status to monitor" \
		|| { echo "(!) process did not start"; tail -5 out/logs/autofarm_run.log; exit 1; }

autofarm-stop: ## Stop a background run started by autofarm-run
	@pkill -f 'tools/fish_autofarm.py' && echo "stopped" || echo "not running"

autofarm-status: ## Net c/min, catch rate and error count for the current log
	@$(PYTHON) $(STATUS) out/logs/autofarm_run.log

autofarm-dry: ## Show the autofarm plan, send nothing
	$(RUN) $(AUTOFARM) $(AUTOFARM_ALL) --dry-run

autofarm-stock: ## Top up the bait list only, then stop
	$(RUN) $(AUTOFARM) $(AUTOFARM_ALL) --restock-only

autofarm-restock: ## Restock the bait list, then start the farm (cold-start safe)
	@$(RUN) $(AUTOFARM) $(AUTOFARM_ALL) --restock-only && \
		$(MAKE) --no-print-directory autofarm-run

autofarm-check: ## Syntax-check the autofarm tooling
	@$(PYTHON) -m py_compile $(AUTOFARM) && echo "syntax OK"

# --- game data --------------------------------------------------------------
# The tables are carved from the game's PCK and are NOT committed: they are
# large, and they are the game's data rather than this project's. A fresh clone
# runs `make tables` once.

tables: ## Carve the PCK and decode the item catalog (first run on a clone)
	@$(MAKE) --no-print-directory tables-refresh

tables-discover: ## Print the current PCK URL and size (nothing is downloaded)
	@$(RUN) $(CARVER) --discover

tables-check: ## Exit non-zero when the carved tables are stale
	@$(RUN) $(CARVER) --check-stale $(CARVE_FLAGS)

tables-carve: ## Carve data/fishing_table.json + data/catalog_compact.bin from the PCK
	@$(RUN) $(CARVER) $(CARVE_FLAGS) $(if $(FORCE),--force,)

tables-catalog: ## Decode data/catalog_compact.bin into out/catalog_hashes.json
	@$(MAKE) --no-print-directory catalog

tables-refresh: tables-carve tables-catalog ## Carve, dump the catalog, re-stamp the lock
	@$(RUN) $(CARVER) --stamp
	@$(RUN) $(CARVER) --check-stale $(CARVE_FLAGS)

catalog: ## Regenerate out/catalog_hashes.json from the item catalog
	@test -x "$(TABLES_GODOT)" || { \
		echo "No Godot binary. Set GODOT_BIN=/path/to/Godot, or: mise install godot"; \
		exit 1; }
	@if [ ! -f project.godot ]; then \
		echo "project.godot missing: Godot needs a project to register the"; \
		echo "class_name globals that dump_catalog.gd uses."; exit 1; fi
	@test -f data/catalog_compact.bin || { \
		echo "data/catalog_compact.bin missing -- run 'make tables-carve' first,"; \
		echo "or 'make tables' for the whole chain."; exit 1; }
	@echo "importing (registers class_name globals; required on a fresh clone)"
	@"$(TABLES_GODOT)" --headless --path . --import >/dev/null 2>&1 || true
	@"$(TABLES_GODOT)" --headless --path . --script tools/dump_catalog.gd 2>&1 \
		| grep -E "wrote|catalog|no variant|not a Dictionary" || true
	@test -s out/catalog_hashes.json || { \
		echo "catalog dump produced nothing -- see the errors above"; exit 1; }

# --- housekeeping -----------------------------------------------------------

clean-payload: ## Remove the generated payload
	@rm -f out/payload.bin && echo "removed out/payload.bin"

clean: ## Remove generated output, keeping carved tables
	@rm -rf out/logs out/payload.bin tools/__pycache__
	@echo "cleaned out/ and __pycache__"
