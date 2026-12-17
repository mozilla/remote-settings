VENV := $(shell echo $${VIRTUAL_ENV-.venv})
INSTALL_STAMP := $(VENV)/.install.stamp
DOC_STAMP := $(VENV)/.doc.install.stamp
SPHINX_BUILDDIR = docs/_build
PSQL_INSTALLED := $(shell psql --version 2>/dev/null)
SOURCES := kinto-remote-settings kinto-slack cronjobs git-reader browser-tests bin
TY_SOURCES := kinto-remote-settings kinto-slack cronjobs git-reader bin
TYPOS_INSTALLED := $(shell typos --version 2>/dev/null)
TRUFFLEHOG_INSTALLED := $(shell trufflehog --version 2>/dev/null)
POSTGRES_PORT ?= 5432
PSQL_CONN := -U postgres -h localhost -p $(POSTGRES_PORT)

help:
	@echo "Please use 'make <target>' where <target> is one of the following commands.\n"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' Makefile | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-30s\033[0m %s\n", $$1, $$2}'
	@echo "\nCheck the Makefile to know exactly what each target is doing."

clean: ## Delete Python cache files
	find . -name '*.pyc' -delete
	find . -name '__pycache__' -type d | xargs rm -rf
	rm -rf .coverage

distclean: clean ## Delete packaging and cache files
	rm -rf *.egg *.egg-info/ dist/ build/

maintainer-clean: distclean ## Delete all non versioned files
	deactivate ; rm -rf .venv/
	rm -rf .pytest_cache
	rm -rf browser-tests/.pytest_cache
	find . -name '*.orig' -delete
	docker compose down --remove-orphans --volumes --rmi all

install: $(INSTALL_STAMP)  ## Install dependencies
$(INSTALL_STAMP): uv.lock
	uv sync --no-install-project --group kinto-remote-settings --group dev --group cronjobs --group git-reader
	touch $(INSTALL_STAMP)

format: $(INSTALL_STAMP)  ## Format code base
	$(VENV)/bin/ruff check --fix $(SOURCES)
	$(VENV)/bin/ruff format $(SOURCES)

lint: $(INSTALL_STAMP)  ## Analyze code base
	$(VENV)/bin/ruff check $(SOURCES)
	$(VENV)/bin/ruff format --check $(SOURCES)
	$(VENV)/bin/ty check $(TY_SOURCES)
	$(VENV)/bin/yamllint -d "{extends: default, rules: {document-start: disable, line-length: disable, indentation: {indent-sequences: consistent}}}" browser-tests/sample-data
ifndef TYPOS_INSTALLED
	$(warning "'typos' is not available please install typos-cli")
else
	typos --force-exclude `git ls-files | grep -v -E '.png|.jpg|.jpeg|.webm'`
endif
ifndef TRUFFLEHOG_INSTALLED
	$(warning "'trufflehog' is not available please install it")
else
	trufflehog filesystem --no-update --fail `git ls-files | grep -v -E 'uv.lock|ecdsa.private.pem'`
endif
	$(VENV)/bin/python bin/repo-python-versions.py

test: $(INSTALL_STAMP)  ## Run unit tests
	PYTHONPATH=. $(VENV)/bin/pytest \
    --cov=kinto-remote-settings \
    --cov=cronjobs \
    --cov=git-reader \
    --cov-report=term-missing \
    --cov-fail-under=99 \
    kinto-remote-settings cronjobs git-reader

browser-test:  ## Run browser tests using Docker
	docker compose --profile=browser-tests build browser-tests -q --build-arg FIREFOX_CACHE_KEY=$$(date +%F)
	docker compose run --rm web migrate
	docker compose run --rm sample-data
	docker compose --profile cronjobs run --rm build-bundles
	docker compose --profile cronjobs run --rm git-export
	docker compose run --rm git-reader gitupdate
	docker compose run --rm browser-tests

build:  ## Build containers
	docker build --file RemoteSettings.Dockerfile --target production --tag remotesettings/server .
	docker compose --profile browser-tests build

build-db:  ## Initialize database 'postgresql://postgres@localhost/testdb'
ifdef PSQL_INSTALLED
	@pg_isready -h localhost -p $(POSTGRES_PORT) 2>/dev/null 1>&2 || (echo Run PostgreSQL before starting tests. && exit 1)
	@echo Creating db...
	@psql -tc "SELECT 1 FROM pg_database WHERE datname = 'testdb'" $(PSQL_CONN) | grep -q 1 || psql -c "CREATE DATABASE testdb ENCODING 'UTF8' TEMPLATE template0;" $(PSQL_CONN)
	@psql -c "ALTER DATABASE testdb SET TIMEZONE TO UTC;" $(PSQL_CONN)
	@echo Done!
else
	@echo PostgreSQL not installed. Please install PostgreSQL to use this command.
endif

start:  ## Run the services using Docker
	docker compose build
	docker compose run --rm web migrate
	docker compose up

stop:  ## Stop the services
	docker compose stop

down:  ## Shutdown all containers and remove volumes
	docker compose down --volumes

install-docs: $(DOC_STAMP)  ## Install documentation build dependencies
$(DOC_STAMP): uv.lock
	uv sync --no-install-project --group docs
	touch $(DOC_STAMP)

docs: install-docs  ## Build documentation
	$(VENV)/bin/sphinx-build --write-all --fail-on-warning --nitpicky --builder html \
	  --doctree-dir $(SPHINX_BUILDDIR)/doctrees docs $(SPHINX_BUILDDIR)/html
	@echo
	@echo "Build finished. The HTML pages are in $(SPHINX_BUILDDIR)/html/index.html"

docs-serve: install-docs  ## Serve the docs on http://localhost:8000, rebuilding on changes
	$(VENV)/bin/sphinx-autobuild --fail-on-warning --nitpicky --builder html \
	  --doctree-dir $(SPHINX_BUILDDIR)/doctrees \
	  docs $(SPHINX_BUILDDIR)/html

lock-all:  ## Lock all uv lock files
	uv lock
	cd browser-tests/
	uv lock
	cd git-reader/
	uv lock
	cd cronjobs/
	uv lock
