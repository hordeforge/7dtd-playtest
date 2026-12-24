ROOT := $(CURDIR)
GAME ?= $(HOME)/.local/share/Steam/steamapps/common/7 Days To Die
MOD_NAME := 7dtd-playtest
DIST := $(ROOT)/dist/$(MOD_NAME)
INSTALL_DIR := $(GAME)/Mods/$(MOD_NAME)
CONNECT_DIR := $(ROOT)/../7dtd-fastconnect
SUITE ?= demo
# Where playtest-review-video puts the captured clip and its review evidence;
# the SUITE names the fixed directory, so repeated runs replace it.
OUT ?= $(ROOT)/.local/capture/$(SUITE)-review
# Backend for the server under test. Empty means "let the orchestrator
# decide": its own PLAYTEST_BACKEND env, else stock. Passing the default
# through as --server instead would make the env var inert for every make
# target, which is how a run ends up on the wrong server.
SERVER ?= $(if $(PLAYTEST_BACKEND),$(PLAYTEST_BACKEND),)
# PROVISION=managed|attach (default managed: a Safehouse instance). READONLY=1
# is attach-only and names a host playtest must never write to; the same
# on/off spellings as PLAYTEST_READONLY, and READONLY=false is not "on".
PROVISION ?=
READONLY ?= $(PLAYTEST_READONLY)
# World for a catalog-only suite; a declarative suite's own `server` block wins.
WORLD_NAME ?= Navezgane
GAME_NAME ?= PlaytestNav
WORLD ?= $(ROOT)/../zdtd-server/worlds/playtest_auto
# stock ServerPort default 26900; zdtd often 27025
PORT ?=
ADMIN_PORT ?= 8081
# Every run starts from a clean world: a hard rule enforced by the
# orchestrator, which wipes the save unconditionally (there is no --reuse-save
# and FRESH=0 cannot opt out). The suites dig and place blocks, so a reused save
# accumulates holes and stale blocks under the test area until dig/place fail on
# the previous run's terrain rather than on anything the server did.
LAPS ?= 1

# One clock for the whole build, so the assembly and the archive that wraps it
# are stamped from the same instant. Unset falls back to the zip epoch
# (1980-01-01, mod_package.DEFAULT_EPOCH) rather than the host clock, so two
# builds of one commit agree without the maintainer setting anything; export
# sends it to `make build`'s dotnet invocation and to mod_package.py, which
# reads the same variable from the environment.
SOURCE_DATE_EPOCH ?= 315532800
export SOURCE_DATE_EPOCH

# Bare `make` prints the target list instead of starting a dotnet build that
# fails cryptically on machines without the game SDK layout.
.DEFAULT_GOAL := help

DOTNET_ROOT ?= $(firstword \
  $(wildcard $(HOME)/.cache/dotnet-sdk) \
  $(wildcard $(HOME)/.dotnet) \
)
ifneq ($(DOTNET_ROOT),)
  export DOTNET_ROOT
  export PATH := $(DOTNET_ROOT):$(PATH)
endif

.PHONY: help doctor build install package uninstall clean require-uv test test-one coverage lint typecheck check dst dst-soak sbom playtest playtest-smoke verify-reproducible \
	playtest-core \
	playtest-demo playtest-bench playtest-gate playtest-full \
	playtest-zdtd playtest-persist playtest-mp playtest-soak-long playtest-apm \
	playtest-residual install-pair playtest-compare playtest-repeat \
	playtest-review-video

help:
	@echo "Offline dev loop (no game install needed):"
	@echo "  make doctor                      name every missing host tool before a gate does"
	@echo "  make test                        run all offline gates (lint + typecheck + suites)"
	@echo "  make test-one GATE=test_dst.py   run one gate (file name under scripts/)"
	@echo "  make test-one GATE=<f> ARGS=...  pass ARGS to that gate (pytest flags reach the pytest one)"
	@echo "  make lint                        ruff + shellcheck over scripts/, yamllint over .github/"
	@echo "  make typecheck                   uv check (ty) over scripts/ ([tool.ty.src])"
	@echo "  make dst [DST_SEEDS=200]         lock deterministic-simulation sweep"
	@echo "  make dst-soak [DST_SOAK_SEC=300] tail-bug hunt: fresh seeds until stopped"
	@echo "  make coverage                    line coverage of scripts/ under the offline gates (.coverage)"
	@echo "  make check                       everything CI runs: test + dst DST_SEEDS=200"
	@echo "  make sbom                        CycloneDX inventory of uv.lock + packages.lock.json (committed)"
	@echo
	@echo "Mod build (needs dotnet SDK 8.0.x + game at GAME=):"
	@echo "  make build | install | install-pair | package | uninstall | clean"
	@echo "  make package                    the release zip: dist/7dtd-playtest-<version>.zip [PACKAGE=path]"
	@echo "  make verify-reproducible        build the archive twice from a clean tree and compare the bytes"
	@echo
	@echo "Live suites (needs game client; see README):"
	@echo "  make playtest SUITE=demo [SERVER=stock|zdtd] [PROVISION=attach READONLY=1]"
	@echo "                                  (SERVER defaults to PLAYTEST_BACKEND, else stock)"
	@echo "  make playtest-smoke | playtest-gate | playtest-demo | playtest-bench LAPS=3"
	@echo "  make playtest-zdtd | playtest-compare | playtest-repeat LAPS=3"
	@echo "  make playtest-review-video SUITE=<id> [INTENT=<path> PROVIDER=<name>]"
	@echo "  make playtest-residual           persist + mp + apm + soak_long"

# Preflight for a clean clone. Each offline target already names the one tool
# it cannot run without, but it stops at the first, so a host missing both
# shellcheck and yamllint needs two failed `make test` runs to learn about two
# tools. This reports every gap in one run and points at the install line for
# each. It is pure shell on purpose: the tool it is here to report a missing
# `uv` cannot be reached through `uv`.
doctor:
	@missing=0; \
	for tool in uv shellcheck yamllint; do \
		command -v $$tool >/dev/null 2>&1 || { \
			missing=1; \
			case $$tool in \
			uv) printf '%s\n' \
				"missing: uv  (every host Python command goes through it)" \
				"  install: curl -LsSf https://astral.sh/uv/install.sh | sh" ;; \
			shellcheck) printf '%s\n' \
				"missing: shellcheck  (lints scripts/*.sh)" \
				"  install: e.g. sudo apt install shellcheck" ;; \
			yamllint) printf '%s\n' \
				"missing: yamllint  (lints .github/**/*.yml; CI always runs it)" \
				"  install: e.g. uv tool install yamllint" \
				"  or run the gate without it locally: make lint SKIP_YAML=1" ;; \
			esac; \
		}; \
	done; \
	if [ $$missing -eq 0 ]; then echo "host tools: uv, shellcheck, yamllint all present"; fi; \
	if read -r pin < "$(ROOT)/.python-version"; then \
		echo "python pinned: $$pin (uv fetches it on first use)"; \
	fi; \
	if command -v dotnet >/dev/null 2>&1; then \
		echo "dotnet: $$(dotnet --version 2>/dev/null) (mod build; floor in global.json)"; \
	else \
		echo "dotnet: absent, so 'make build' and the live suites cannot run (the offline gates can)"; \
	fi; \
	if [ $$missing -ne 0 ]; then \
		echo ""; echo "every gap above blocks a documented target; see README Requirements"; \
		exit 2; \
	fi

build:
	@test -f "$(GAME)/7DaysToDie.x86_64" -o -f "$(GAME)/7DaysToDie.exe" || { \
		echo "game not found at GAME=$(GAME)"; \
		echo "set GAME=/path/to/7 Days To Die (csproj needs its DLLs to reference)"; \
		exit 2; }
	@for dll in "$(GAME)/7DaysToDie_Data/Managed/Assembly-CSharp.dll" \
		"$(GAME)/Mods/0_TFP_Harmony/0Harmony.dll"; do \
		test -f "$$dll" || { \
			echo "missing build reference: $$dll"; \
			echo "the game install must be complete (0_TFP_Harmony too) before make build"; \
			exit 2; }; \
	done
	LC_ALL=C TZ=UTC SOURCE_DATE_EPOCH="$(SOURCE_DATE_EPOCH)" \
	DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1 \
	dotnet build "$(ROOT)/Source/PlayTestMod/PlayTestMod.csproj" -c Release -v q \
		-p:GameRoot="$(GAME)" -p:RestoreLockedMode=true
	cp -f "$(ROOT)/ModInfo.xml" "$(DIST)/"
	@echo "OK → $(DIST)"

install: build
	mkdir -p "$(INSTALL_DIR)"
	cp -f "$(DIST)/ModInfo.xml" "$(DIST)/7dtd-playtest.dll" "$(INSTALL_DIR)/"
	@echo "Installed → $(INSTALL_DIR)"

install-pair:
	@test -d "$(CONNECT_DIR)" || { \
		echo "7dtd-fastconnect not found at $(CONNECT_DIR)"; \
		echo "clone it first (see README: Join/auto-connect), or install playtest only:"; \
		echo "  make install"; \
		exit 2; }
	$(MAKE) install
	$(MAKE) -C "$(CONNECT_DIR)" install GAME="$(GAME)"

uninstall:
	rm -rf "$(INSTALL_DIR)"
	@echo "Removed $(INSTALL_DIR)"

# The release archive, from the same dist tree `make install` copies. The
# entry list, order, timestamps, modes and host byte are pinned by
# scripts/mod_package.py, so two builds of one source produce the same file.
# PACKAGE names the output file; an unset value is a directory, and the
# archive is named from the version in the manifest that ships inside it.
PACKAGE ?=
package: build
	$(UV) "$(ROOT)/scripts/mod_package.py" --dist "$(DIST)" \
		$(if $(PACKAGE),--out "$(PACKAGE)",)

# Rebuild-and-compare. The archive is reproducible by construction
# (scripts/mod_package.py pins the entry set, order, timestamps, modes and host
# byte) and the assembly is deterministic (csproj: Deterministic + PathMap + no
# SDK git query, over a clock and locale `make build` pins), but nothing ran
# the two halves end to end twice on one machine, so a stale dist/ or a build
# that reads the host would still produce an archive. `clean` runs between the
# two builds, so the second one is a full rebuild rather than an up-to-date
# no-op. Not in CI: it needs a game install. The scratch lives under .local/
# (gitignored) because `make clean` removes dist/ wholesale.
VERIFY_DIR := $(ROOT)/.local/verify
verify-reproducible:
	@command -v cmp >/dev/null 2>&1 || { \
		echo "'cmp' is not on PATH; it is what compares the two archives."; \
		exit 2; }
	@mkdir -p "$(VERIFY_DIR)"
	$(MAKE) clean
	$(MAKE) package PACKAGE="$(VERIFY_DIR)/first.zip"
	$(MAKE) clean
	$(MAKE) package PACKAGE="$(VERIFY_DIR)/second.zip"
	@if cmp -s "$(VERIFY_DIR)/first.zip" "$(VERIFY_DIR)/second.zip"; then \
		echo "OK: two clean builds produced identical archives"; \
	else \
		echo "FAIL: the archive is not a function of the source tree."; \
		echo "  compare them with: diffoscope $(VERIFY_DIR)/first.zip $(VERIFY_DIR)/second.zip"; \
		exit 1; \
	fi

clean:
	rm -rf "$(ROOT)/dist" "$(ROOT)/Source/PlayTestMod/bin" "$(ROOT)/Source/PlayTestMod/obj"

# All host Python goes through uv so every machine uses one interpreter
# honoring requires-python >=3.11 (bare python3 may be older on some distros).
# --locked fails instead of silently re-resolving when pyproject.toml and
# uv.lock disagree, so a build can never drift from the committed lock.
UV := uv run --locked --project "$(ROOT)" python

# Preflight for every target that shells out to a host tool no lockfile can
# provide. uv is the one every host Python command goes through, so a missing
# one is named once here instead of printing a bare "not found" inside a new
# contributor's first gate.
require-uv:
	@command -v uv >/dev/null 2>&1 || { \
		echo "'uv' is not on PATH; every host Python command goes through it."; \
		echo "  install: curl -LsSf https://astral.sh/uv/install.sh | sh"; \
		echo "  see README: Requirements"; \
		exit 2; }

# The one gate a contributor's host can legitimately be unable to run (no
# yamllint, no package manager to install it). CI never sets it, so a workflow
# edit that only passes locally fails the push.
SKIP_YAML ?=

# Lint gate: ruff with the defect-oriented rule set from pyproject.toml
# ([tool.ruff]), shellcheck over the bash helpers under scripts/, and yamllint
# over the shipped workflow YAML (.github/, config in .yamllint.yml). All three
# are preinstalled on GitHub runners, so local and CI run one identical gate.
# shellcheck and yamllint are host tools no lockfile can provide: name a missing
# one instead of letting make print a bare "not found".
lint: require-uv
	@command -v shellcheck >/dev/null 2>&1 || { \
		echo "make lint: 'shellcheck' is not on PATH; it lints scripts/*.sh."; \
		echo "  install it with your package manager, e.g.: sudo apt install shellcheck"; \
		exit 2; }
	@if [ "$(SKIP_YAML)" = 1 ]; then \
		echo "make lint: SKIP_YAML=1, the .github/ YAML gate did not run locally"; \
	elif command -v yamllint >/dev/null 2>&1; then :; \
	else \
		echo "make lint: 'yamllint' is not on PATH; it lints .github/**/*.yml."; \
		echo "  install it with uv or your package manager, e.g.: uv tool install yamllint"; \
		echo "  or, on a host that cannot install it, run: make lint SKIP_YAML=1"; \
		echo "  (CI always runs it, so a skipped gate still blocks the merge)"; \
		exit 2; \
	fi
	@cd "$(ROOT)" && uv run --locked ruff check scripts
	@cd "$(ROOT)" && uv run --locked ruff format --check scripts
	@cd "$(ROOT)" && shellcheck scripts/*.sh
	@if [ "$(SKIP_YAML)" != 1 ]; then cd "$(ROOT)" && yamllint -c .yamllint.yml .github/; fi

# Type gate: uv check runs the locked ty. Configuration from pyproject.toml ([tool.ty.src]).
typecheck: require-uv
	@cd "$(ROOT)" && uv check --locked --preview-features check-command

# Every offline gate, in run order. `test` and `coverage` both expand this one
# list: a gate added to only one of them is what let two gates run un-measured.
GATES := \
	test_catalog_surface.py \
	test_version_surface.py \
	test_version_surface_units.py \
	test_scenario_provider_surface.py \
	test_readme_surface.py \
	test_chat_probe_surface.py \
	test_mining_probe_surface.py \
	test_player_survivability_surface.py \
	test_stock_peer_client.py \
	test_playtest_lock.py \
	test_dst.py \
	test_no_unbound_locals.py \
	test_report_surface.py \
	test_playtest_run_units.py \
	test_quarantine_restore.py \
	test_playtest_targets.py \
	test_suite_loader.py \
	test_suite_refs.py \
	test_playtest_compare.py \
	test_capture_video_surface.py \
	test_video_review.py \
	test_mod_package.py \
	test_windows_path_surface.py \
	test_gate_list.py \
	test_dep_sbom.py \
	test_coverage_badge.py \
	test_build_surface.py

test: lint typecheck
	@for gate in $(GATES); do \
		echo "$(UV) scripts/$$gate"; \
		$(UV) "$(ROOT)/scripts/$$gate" || exit 1; \
	done

# Line coverage of the orchestrator modules under the same offline gates
# `make test` runs (same list, same order, same interpreter pin). Writes
# .coverage in the repo root; CI renders it into the README badge with
# scripts/coverage_badge.py. Subprocess-based DST simulation is not traced.
# coverage comes from the locked dev group (pyproject.toml), not a
# `--with` side-install, so CI measures with hash-pinned bytes.
COV := $(UV)

coverage: require-uv
	@cd "$(ROOT)" && rm -f .coverage .coverage.*
	@for gate in $(GATES); do \
		echo "coverage run scripts/$$gate"; \
		$(COV) -m coverage run --append --source=scripts \
			"$(ROOT)/scripts/$$gate" || exit 1; \
	done
	$(COV) -m coverage report -m

# One gate while iterating: make test-one GATE=test_dst.py
# ARGS reaches the gate's own runner, so the pytest-backed gate can select
# one test: make test-one GATE=test_playtest_compare.py ARGS="-k identical"
GATE ?=
ARGS ?=
test-one: require-uv
	@test -n "$(GATE)" || { \
		echo "usage: make test-one GATE=<gate file name, e.g. GATE=test_dst.py> [ARGS=...]"; \
		exit 2; }
	@test -f "$(ROOT)/scripts/$(GATE)" || { \
		echo "unknown gate: scripts/$(GATE)"; \
		echo "known gates:"; \
		for gate in $(GATES); do echo "  $$gate"; done; \
		exit 2; }
	$(UV) "$(ROOT)/scripts/$(GATE)" $(ARGS)

# CycloneDX inventory of the two committed lockfiles, so a release publishes
# what it depends on. Reads uv.lock and Source/PlayTestMod/packages.lock.json
# (both hash-pinned) rather than resolving, so it needs no network and no
# scanner. The output is a committed file, not a build artifact: a consumer
# scanning the tag reads it straight from the checkout, and
# scripts/test_dep_sbom.py fails the push when it drifts from the lockfiles,
# so the published inventory cannot describe a dependency set this tree no
# longer resolves. Override SBOM to write a copy elsewhere.
SBOM ?= $(ROOT)/sbom/7dtd-playtest.cdx.json
sbom: require-uv
	@mkdir -p "$(dir $(SBOM))"
	$(UV) "$(ROOT)/scripts/dep_sbom.py" "$(SBOM)"
	@echo "OK -> $(SBOM)"

# The full local verification, identical to .github/workflows/ci.yml.
check:
	$(MAKE) test
	$(MAKE) dst DST_SEEDS=200

# Deterministic simulation of the exclusivity lock. No game, no server, no
# wall-clock waiting: DST_SEEDS runs of simulated multi-agent contention with
# crash / torn-write / corruption / clock-skew faults, all driven by one seed
# each. A failure prints the seed and the command to replay it exactly.
DST_SEEDS ?= 200
DST_AGENTS ?= 3
dst: require-uv
	$(UV) "$(ROOT)/scripts/dst_run.py" --regressions
	$(UV) "$(ROOT)/scripts/dst_run.py" --iterations "$(DST_SEEDS)" --agents "$(DST_AGENTS)"

# Tail-bug hunt: keep drawing fresh seeds for DST_SOAK_SEC wall seconds and
# record any failing seed in scripts/dst_seeds.txt.
DST_SOAK_SEC ?= 300
dst-soak: require-uv
	$(UV) "$(ROOT)/scripts/dst_run.py" --soak "$(DST_SOAK_SEC)" \
		--agents "$(DST_AGENTS)" --record --quiet

# Full host orchestration: stock dedicated (default) + client, score logs.
# SERVER=stock|zdtd  WORLD_NAME=Navezgane  PORT= (empty → backend default)
playtest: install-pair require-uv
	@mkdir -p "$(WORLD)"
	PLAYTEST_LAPS="$(LAPS)" \
	$(UV) "$(ROOT)/scripts/playtest_run.py" \
		$(if $(PROVISION),--provision "$(PROVISION)",) \
		$(if $(filter 1 true yes on,$(READONLY)),--readonly,) \
		$(if $(SERVER),--server "$(SERVER)",) \
		--suite "$(SUITE)" \
		--world-name "$(WORLD_NAME)" \
		--game-name "$(GAME_NAME)" \
		--world "$(WORLD)" \
		$(if $(PORT),--port "$(PORT)",) \
		--admin-port "$(ADMIN_PORT)" \
		$(EXTRA_ARGS)

playtest-smoke:
	$(MAKE) playtest SUITE=smoke SERVER="$(SERVER)"

playtest-core:
	$(MAKE) playtest SUITE=gate SERVER="$(SERVER)"

playtest-demo:
	$(MAKE) playtest SUITE=demo SERVER="$(SERVER)"

playtest-bench:
	$(MAKE) playtest SUITE=benchmark SERVER="$(SERVER)" LAPS="$(LAPS)"

playtest-gate:
	$(MAKE) playtest SUITE=gate SERVER="$(SERVER)"

playtest-full:
	$(MAKE) playtest SUITE=full SERVER="$(SERVER)"

playtest-zdtd:
	$(MAKE) playtest SUITE=demo SERVER=zdtd PORT=27025

# Multi-phase rejoin (setup → saveworld → rejoin verify).
playtest-persist:
	$(MAKE) playtest SUITE=persist SERVER="$(SERVER)" EXTRA_ARGS="--timeout 600"

# Multi-peer via loadgen bots.
playtest-mp:
	$(MAKE) playtest SUITE=mp SERVER="$(SERVER)" EXTRA_ARGS="--timeout 400"

# Real ≥15 min host soak (wall clock).
playtest-soak-long:
	$(MAKE) playtest SUITE=soak_long SERVER="$(SERVER)" EXTRA_ARGS="--timeout 1200"

# Capture the suite's staged clips, then (with INTENT=) review them through
# the deadeye gateway. One self-contained folder under .local/capture/: the
# clip's mp4, contact sheet, client.log, and the review evidence. Repeated
# runs of the same SUITE replace the fixed target directory.
playtest-review-video: require-uv
	@test -n "$(SUITE)" || { echo "playtest-review-video: SUITE=<id> is required" >&2; exit 2; }
	@$(ROOT)/scripts/capture_video.sh --suite "$(SUITE)" --out "$(OUT)"
	@if [ -n "$(INTENT)" ]; then \
		$(UV) $(ROOT)/scripts/review_video.py "$(OUT)" --intent "$(INTENT)" \
			$(if $(PROVIDER),--provider "$(PROVIDER)",) --allow-network --json; \
	else \
		echo "note: INTENT= not set; clip captured, review skipped"; \
	fi

# Flake detection: run a suite LAPS times, fresh server each lap, aggregate
# the per-lap report JSON (playtest_repeat.sh). Exit nonzero unless every lap
# is clean. LAPS defaults to 1 (pass LAPS=3 for real flake detection);
# SUITE?=demo; extra orchestrator args via EXTRA_ARGS.
playtest-repeat: require-uv
	bash "$(ROOT)/scripts/playtest_repeat.sh" --laps "$(LAPS)" --suite "$(SUITE)" $(EXTRA_ARGS)

# zdtd APM dump attach.
playtest-apm:
	$(MAKE) playtest SUITE=apm SERVER=zdtd PORT=27025 EXTRA_ARGS="--timeout 300"

# Same suite against stock AND zdtd, diffed per case into
# workspace/comparison-playtest/<suite>/playtest-compare.{md,json}. A per-case
# delta is a finding to triage (zdtd bug vs harness artifact vs known
# divergence), never a pass to fake. SUITE is the Makefile default (demo).
#
# Integrity rule: the side dirs are wiped before each side runs, so a side
# that fails to start (port collision, missing binary, refused lock) leaves NO
# report; playtest_compare.py then refuses to diff (exit 2) instead of
# re-diffing stale logs from a previous session. The stale evidence is removed
# on failure so a phantom "compared" result cannot survive. The per-side `||
# true` only tolerates suites whose cases FAIL, not sides that never ran.
playtest-compare: install-pair require-uv
	@rm -rf "$(ROOT)/workspace/comparison-playtest/$(SUITE)"
	@mkdir -p "$(ROOT)/workspace/comparison-playtest/$(SUITE)/stock" \
		"$(ROOT)/workspace/comparison-playtest/$(SUITE)/zdtd"
	$(MAKE) playtest SUITE="$(SUITE)" SERVER=stock \
		EXTRA_ARGS="--logdir $(ROOT)/workspace/comparison-playtest/$(SUITE)/stock" || true
	$(MAKE) playtest SUITE="$(SUITE)" SERVER=zdtd PORT=27025 \
		EXTRA_ARGS="--logdir $(ROOT)/workspace/comparison-playtest/$(SUITE)/zdtd" || true
	$(UV) "$(ROOT)/scripts/playtest_compare.py" \
		--stock-dir "$(ROOT)/workspace/comparison-playtest/$(SUITE)/stock" \
		--zdtd-dir "$(ROOT)/workspace/comparison-playtest/$(SUITE)/zdtd" \
		--out "$(ROOT)/workspace/comparison-playtest/$(SUITE)" \
		--require-fresh-minutes 180 \
		|| { rm -f "$(ROOT)/workspace/comparison-playtest/$(SUITE)/playtest-compare.md" \
			"$(ROOT)/workspace/comparison-playtest/$(SUITE)/playtest-compare.json"; exit 1; }

# All residual suites (mp + short soak in residual alias; persist/soak_long/apm separate).
# Full residual promotion gate (four host targets). Not the same as client
# suite alias residual (= mp + short soak only). See README residual split.
playtest-residual:
	$(MAKE) playtest-persist SERVER="$(SERVER)"
	$(MAKE) playtest-mp SERVER="$(SERVER)"
	$(MAKE) playtest-apm
	$(MAKE) playtest-soak-long SERVER="$(SERVER)"
