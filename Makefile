# soapbot developer entry points.
#
# The point of this file is that a contributor never has to read a document to
# find the right command. Every gate in `check` is also a step of the CI `backend`
# job, so "works on my machine" and "passes in CI" are the same command rather than
# two similar ones. The two exceptions (git history, network) are named at `check`.

PY ?= python
VENV ?= .venv
ifeq ($(OS),Windows_NT)
	BIN := $(VENV)/Scripts
else
	BIN := $(VENV)/bin
endif

.PHONY: help venv install dev test lint fmt typecheck contrast check webui build ui run doctor clean check-deps console-encoding progress deploy-check doclinks ipc-audit boundary-audit guard desktop-check desktop

help:
	@echo "make install    创建虚拟环境并安装开发依赖"
	@echo "make test       运行全部后端测试"
	@echo "make lint       静态检查（ruff）"
	@echo "make fmt        自动格式化 + 修可修问题"
	@echo "make typecheck  mypy 原始输出（存量错误非零，仅查看）"
	@echo "make mypy-baseline 类型错误总数只降不升（阻断，含在 check 内）"
	@echo "make contrast   WCAG 对比度校验（含在 check 内）"
	@echo "make a11y       可访问性静态检查（含在 check 内）"
	@echo "make gaps       测试断层扫描：孤儿模块与过期数字（含在 check 内）"
	@echo "make doclinks   文档相对链接检查（含在 check 内）"
	@echo "make orphan-docs 反向门禁：从未被引用的孤儿文档（含在 check 内）"
	@echo "make check      CI backend 全部本地可跑门禁 + test（差集只有两项，见下）"
	@echo "make check-deps 依赖清单一致性（requirements.txt vs pyproject.toml）"
	@echo "make console-encoding  脚本打印中文前必须 reconfigure(utf-8)"
	@echo "make deploy-check 容器部署配置静态检查（不需要 docker）"
	@echo "make ipc-audit   插件进程 / IPC 边界静态审计（含在 check 内）"
	@echo "make boundary-audit  20 项安全与错误日志边界审计（含在 check 内）"
	@echo "make desktop-check  桌面壳静态门禁：CSP、单实例、探测、不拉起后端（含在 check 内）"
	@echo "make desktop    构建 Tauri 桌面壳（需要 Rust 与 WebView2）"
	@echo "make guard       只读巡检插件 worker 进程（需要 docker / ps）"
	@echo "make ui         构建前端到 src/soapbot/webui/dist"
	@echo "make progress   启动开发进度看板 http://127.0.0.1:8099/"
	@echo "make run        启动服务（自动先构建前端）"
	@echo "make doctor     部署姿态检查"

venv:
	$(PY) -m venv $(VENV)

install: venv
	$(BIN)/python -m pip install --upgrade pip
	$(BIN)/python -m pip install -e ".[dev]"

# Editable install over a wheel on purpose: the panel is served from
# `src/soapbot/webui/dist`, so a build there is picked up without reinstalling.
dev: install ui

test:
	$(BIN)/python -m pytest -q

lint:
	$(BIN)/python -m ruff check src tests

fmt:
	$(BIN)/python -m ruff check --fix src tests
	$(BIN)/python -m ruff format src tests

typecheck:
	$(BIN)/python -m mypy src

# Not `typecheck`: raw mypy exits non-zero on the existing backlog, so it can never be
# in `check`. This one fails only when the count grows past the pinned baseline, so it
# can block without asking anyone to fix the backlog first.
mypy-baseline:
	$(BIN)/python scripts/check_mypy_baseline.py

version:
	$(BIN)/python scripts/check_version_consistency.py

contrast:
	$(BIN)/python scripts/check_contrast.py

# Static gaps: modules no test names, and "N passed" in prose that disagrees with the
# board. `--strict` also fails when the orphan set drifts from scripts/test_gaps_baseline.txt.
gaps:
	$(BIN)/python scripts/check_test_gaps.py --strict

a11y:
	$(BIN)/python scripts/check_a11y.py

# A relative link that moved one directory deeper is invisible until someone clicks it.
# The README split into docs/ broke four at once, so it is a gate now.
doclinks:
	$(BIN)/python scripts/check_doc_links.py

# The reverse of doclinks: a document nobody links is a document nobody finds.
# Two real docs sat unlinked for months (QQ quickstart, persona growth) while
# every gate stayed green — "the link works" and "anyone can find it" are
# different properties.
orphan-docs:
	$(BIN)/python scripts/check_orphan_docs.py

# Both child programs are standalone -I scripts; a static audit is what keeps the
# protocol's negative invariants (no pickle, one frame budget, correlated frames,
# parent-side authorization, stdout drain, process cap) from quietly regressing.
ipc-audit:
	$(BIN)/python scripts/check_plugin_ipc.py

# The 20 contracts in docs/security-boundaries.md. Same command CI runs; a local
# gate that differs from CI is a gate nobody trusts.
boundary-audit:
	$(BIN)/python scripts/check_security_boundaries.py

# The Tauri shell is a build-time artifact, so CI cannot run `cargo build` in `make check`
# on a machine without Rust. This gate reads the config instead: no wildcard CSP, no
# remote asset, single-instance registered, health probe present, no backend spawn.
desktop-check:
	$(BIN)/python scripts/check_desktop.py

# The Flutter client ships as a binary anyone can unpack. Three mistakes survive every
# build and every widget test: tokens in SharedPreferences (plaintext plist/XML),
# badCertificateCallback returning true (TLS off), and a JavaScriptChannel on a webview.
mobile-check:
	$(BIN)/python scripts/check_mobile.py

# A tag is a mutable ref: the 2026 scanner-action compromise force-pushed 76 of 77 tags.
# Every `uses:` must be a 40-hex SHA (or a local path / digest-pinned image), and the
# workflow must declare its token permissions instead of inheriting the default.
workflows-check:
	$(BIN)/python scripts/check_workflows.py

# A .pth in site-packages runs at every interpreter start, before any of our code and
# whether or not its package is imported. This is detection, not prevention: by the
# time it prints, a planted file has already run — so a finding means rotating
# credentials, not just deleting the file.
site-packages-check:
	$(BIN)/python scripts/check_site_packages.py

# Needs Rust + WebView2. Not part of `check`; run it when touching desktop/.
desktop:
	cd desktop && npm install && npm run build

# Read-only: reports worker count, zombies and health. Never restarts a process.
guard:
	$(BIN)/python scripts/plugin_worker_guard.py --self-test

# The board is a static page; this is the shortest way to look at it without
# remembering the flags. Must be HTTP — `file://` blocks the fetch of progress.json.
progress:
	@echo "http://127.0.0.1:8099/  (Ctrl+C 停止)"
	$(BIN)/python -m http.server 8099 --directory docs/progress

# `check` is every gate the CI `backend` job runs that can also run here. Two of them
# cannot, and the difference is deliberate rather than an oversight:
#
#   check_secrets.py --committed  needs the git history of the commit under review;
#                                 locally it would scan whatever happens to be staged.
#   pip-audit                     needs the network. A gate that fails when PyPI is
#                                 slow is a gate people learn to re-run until green.
#
# Everything else is in the list below, including the three that used to be CI-only
# (`check-deps`, `console-encoding`, `deploy-check`). They were seconds-fast, offline
# and deterministic — exactly the gates that should have been local, and their absence
# is why a contributor could get a green `make check` and a red `backend` job.
# `tests/test_gate_parity.py` now fails if this list and ci.yml drift apart again.
#
# Type checking stays separate because its baseline is not clean yet (79 pre-existing
# errors); folding it in would make `make check` fail on a correct change and train
# people to ignore the target.
# Contrast rides along with `check` because it is the one accessibility rule that can
# be verified mechanically. Auditing focus order or ARIA still needs a human; a
# palette regression does not, and a palette regression is what actually happens.
check: lint version check-deps lock-check console-encoding deploy-check contrast a11y gaps doclinks orphan-docs ipc-audit boundary-audit desktop-check mobile-check workflows-check site-packages-check protocol-check mypy-baseline test

# `npm ci` when a lockfile exists so CI and a fresh clone resolve identically.
webui:
	cd webui && (test -f package-lock.json && npm ci || npm install)

ui: webui
	cd webui && npm run build

build:
	$(BIN)/python -m build

run: ui
	$(BIN)/python -m soapbot.cli start

doctor:
	$(BIN)/python -m soapbot.cli doctor

# Fails when requirements.txt and pyproject.toml disagree, so the two cannot drift
# silently — a stale requirements.txt is how a deployment ends up running a
# dependency set nobody tested.
check-deps:
	$(BIN)/python scripts/check_deps.py

# requirements.txt pins the direct dependencies only, without hashes; the lock names
# the whole closure with a sha256 per artefact. This gate keeps the two from drifting
# and refuses a lock that lost its hashes or picked up a range.
lock-check:
	$(BIN)/python scripts/check_requirements_lock.py

# The protocol contract is only real if the reference end still implements it. The
# suite binds an ephemeral loopback port and makes no external connection.
protocol-check:
	$(BIN)/python scripts/check_protocol_conformance.py

# A script that prints Chinese without forcing UTF-8 dies on the Windows runner and
# nowhere else. That has cost two red builds; the rule is mechanical, so it is a gate.
console-encoding:
	$(BIN)/python scripts/check_console_encoding.py

# Container config cannot be *executed* here (no docker on this machine), but the
# mistakes that make `compose up` fail are findable without a daemon — and two of them
# were present until this target existed. Pass MIRROR=... on a host that needs one.
MIRROR ?=
deploy-check:
	$(BIN)/python scripts/check_deploy.py $(if $(MIRROR),--mirror $(MIRROR),)

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache .mypy_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
