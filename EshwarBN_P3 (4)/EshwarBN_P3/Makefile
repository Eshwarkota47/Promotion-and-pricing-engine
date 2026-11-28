.PHONY: install test up down harness bench
install:  ; pip install -r requirements-dev.txt
test:     ; python -m pytest -q
up:       ; docker compose up --build -d
down:     ; docker compose down -v
harness:  ; docker compose run --rm harness      # needs `make up` first
bench:    ; python harness/bench.py
