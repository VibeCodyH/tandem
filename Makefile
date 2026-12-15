PYTHON ?= .venv/bin/python
FREEFALL ?= .venv/bin/freefall

.PHONY: install app voice doctor demo bench test link

install:
	uv venv --python /usr/bin/python3 --system-site-packages .venv
	uv pip install --python $(PYTHON) -e ".[dev]"

app:
	$(FREEFALL) app

voice:
	$(FREEFALL) app --voice

doctor:
	$(FREEFALL) doctor

demo:
	$(FREEFALL) run --dry-run --provider fake:demo --text "demo test"

bench:
	$(FREEFALL) bench -n 10

test:
	.venv/bin/pytest

link:
	mkdir -p ~/.local/bin
	ln -sf "$(CURDIR)/.venv/bin/freefall" ~/.local/bin/freefall
	ln -sf "$(CURDIR)/.venv/bin/freefall-app" ~/.local/bin/freefall-app
	@echo "Linked freefall and freefall-app into ~/.local/bin"
