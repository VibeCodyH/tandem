TANDEM ?= .venv/bin/tandem

.PHONY: install app voice doctor demo bench test link

install:
	./install.sh

app:
	$(TANDEM) app

voice:
	$(TANDEM) app --voice

doctor:
	$(TANDEM) doctor

demo:
	$(TANDEM) run --dry-run --provider fake:demo --text "demo test"

bench:
	$(TANDEM) bench -n 10

test:
	.venv/bin/pytest

link:
	@test -x .venv/bin/tandem || { echo "Tandem is not installed yet. Run ./install.sh"; exit 1; }
	mkdir -p ~/.local/bin
	ln -sf "$(CURDIR)/.venv/bin/tandem" ~/.local/bin/tandem
	ln -sf "$(CURDIR)/.venv/bin/tandem-app" ~/.local/bin/tandem-app
	@echo "Linked tandem and tandem-app into ~/.local/bin"
