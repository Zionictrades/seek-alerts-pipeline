.PHONY: setup run fmt

setup:
	python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt

run:
	. .venv/bin/activate && python main.py

fmt:
	@echo "No formatter configured; add black/ruff if desired."