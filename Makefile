# /!\ /!\ /!\ /!\ /!\ /!\ /!\ DISCLAIMER /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\
#
# This Makefile is only meant to be used for DEVELOPMENT purpose as we are
# changing the user id that will run in the container.
#
# PLEASE DO NOT USE IT FOR YOUR CI/PRODUCTION/WHATEVER...
#
# /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\ /!\
#
# Note to developers:
#
# While editing this file, please respect the following statements:
#
# 1. Every variable should be defined in the ad hoc VARIABLES section with a
#    relevant subsection
# 2. Every new rule should be defined in the ad hoc RULES section with a
#    relevant subsection depending on the targeted service
# 3. Rules should be sorted alphabetically within their section
# 4. When a rule has multiple dependencies, you should:
#    - duplicate the rule name to add the help string (if required)
#    - write one dependency per line to increase readability and diffs
# 5. .PHONY rule statement should be written after the corresponding rule
# ==============================================================================
# VARIABLES

ESC := $(shell printf '\033')
BOLD := $(ESC)[1m
RESET := $(ESC)[0m
GREEN := $(ESC)[1;32m


# -- Database

DB_HOST            = postgresql
DB_PORT            = 5432

# -- Docker
# Get the current user ID to use for docker run and docker exec commands
DOCKER_UID          = $(shell id -u)
DOCKER_GID          = $(shell id -g)
DOCKER_USER         = $(DOCKER_UID):$(DOCKER_GID)
COMPOSE             = DOCKER_USER=$(DOCKER_USER) docker compose
COMPOSE_EXEC        = $(COMPOSE) exec
COMPOSE_EXEC_APP    = $(COMPOSE_EXEC) app-dev
COMPOSE_RUN         = $(COMPOSE) run --rm
COMPOSE_RUN_APP     = $(COMPOSE_RUN) app-dev
COMPOSE_RUN_APP_NO_DEPS = $(COMPOSE) run --rm --no-deps app-dev
COMPOSE_RUN_AUDIO_EXTRACTOR_NO_DEPS = $(COMPOSE) run --rm --no-deps audio-extractor-dev
COMPOSE_RUN_CROWDIN = $(COMPOSE_RUN) crowdin crowdin
WAIT_DB             = @$(COMPOSE_RUN) dockerize -wait tcp://$(DB_HOST):$(DB_PORT) -timeout 60s

# -- Backend
MANAGE              = $(COMPOSE_RUN_APP) python manage.py

# -- Frontend
PATH_FRONT          = ./src/frontend

# -- Mobile
PATH_MOBILE          = ./src/mobile

# ==============================================================================
# RULES

default: help

data/media:
	@mkdir -p data/media

data/static:
	@mkdir -p data/static

# -- Project

create-env-files: ## Copy the dist env files to env files
create-env-files: \
	env.d/development/common \
	env.d/development/crowdin \
	env.d/development/postgresql \
	env.d/development/kc_postgresql \
	env.d/development/audio-extractor \
	env.d/development/rustfs \
	env.d/development/keycloak
.PHONY: create-env-files

bootstrap: ## Prepare Docker images for the project
bootstrap: \
	data/media \
	data/static \
	create-env-files \
	build \
	migrate \
	demo \
	back-i18n-compile \
	run
.PHONY: bootstrap

# -- Docker/compose
build: ## build the project containers
	@$(MAKE) build-audio-extractor
	@$(MAKE) build-backend
	@$(MAKE) build-frontend
.PHONY: build

build-audio-extractor: ## build audio extractor and S3 gateway containers
	@$(COMPOSE) build audio-extractor-dev s3-gateway
.PHONY: build-audio-extractor

build-backend: ## build the app-dev container
	@$(COMPOSE) build app-dev
.PHONY: build-backend

build-frontend: ## build the frontend container
	@$(COMPOSE) build frontend
.PHONY: build-frontend

down: ## stop and remove containers, networks, images, and volumes
	@$(COMPOSE) down
.PHONY: down

logs: ## display app-dev logs (follow mode)
	@$(COMPOSE) logs -f app-dev
.PHONY: logs

run-backend: ## start only the backend application and all needed services
	@$(COMPOSE) up --force-recreate -d celery-dev celery-transcription-dev \
	  audio-extractor-transcoding-dev audio-extractor-validation-dev --remove-orphans
	@$(COMPOSE) up --force-recreate -d nginx
	@echo "Wait for postgresql to be up..."
	@$(WAIT_DB)
.PHONY: run-backend


run:
run: ## start the wsgi (production) and development server
	@$(MAKE) run-backend
	@$(COMPOSE) up --force-recreate -d frontend
.PHONY: run

status: ## an alias for "docker compose ps"
	@$(COMPOSE) ps
.PHONY: status

stop: ## stop the development server using Docker
	@$(COMPOSE) stop
.PHONY: stop

# -- Front

frontend-development-install: ## install the frontend locally
	cd $(PATH_FRONT) && npm i
.PHONY: frontend-development-install

frontend-lint: ## run the frontend linter
	cd $(PATH_FRONT) && npm run lint
.PHONY: frontend-lint

frontend-format: ## run the frontend format
	cd $(PATH_FRONT) && npm run format
.PHONY: frontend-format

run-frontend-development: ## run the frontend in development mode
	@$(COMPOSE) stop frontend
	cd $(PATH_FRONT) && npm run dev
.PHONY: run-frontend-development

# -- Mobile

mobile-lint: ## run the mobile linter
	cd $(PATH_MOBILE) && yarn lint && yarn tsc
.PHONY: mobile-lint

mobile-format: ## run the mobile format
	cd $(PATH_MOBILE) && yarn format
.PHONY: mobile-format

# -- Backend

demo: ## flush db then create a demo for load testing purpose
	@$(MAKE) resetdb
	@$(MANAGE) create_demo
.PHONY: demo

lint: ## lint back-end python sources
lint: \
  lint-backend \
  lint-audio-extractor
.PHONY: lint

# Nota bene: Black should come after isort just in case they don't agree...
lint-backend: ## lint back-end python sources
lint-backend: \
  lint-ruff-format-backend \
  lint-ruff-check-backend \
  lint-pylint-backend
.PHONY: lint-backend

lint-ruff-format-backend: ## format back-end Python sources with Ruff
	@echo 'lint:backend:ruff-format started…'
	@$(COMPOSE_RUN_APP_NO_DEPS) ruff format .
.PHONY: lint-ruff-format-backend

lint-ruff-check-backend: ## lint back-end Python sources with Ruff
	@echo 'lint:backend:ruff-check started…'
	@$(COMPOSE_RUN_APP_NO_DEPS) ruff check . --fix
.PHONY: lint-ruff-check-backend
lint-pylint-backend: ## lint back-end Python sources with pylint
	@echo 'lint:backend:pylint started…'
	@$(COMPOSE_RUN_APP_NO_DEPS) pylint dictaphone demo core
.PHONY: lint-pylint-backend

# Nota bene: Black should come after isort just in case they don't agree...
lint-audio-extractor: ## lint back-end python sources
lint-audio-extractor: \
  lint-ruff-format-audio-extractor \
  lint-ruff-check-audio-extractor \
  lint-pylint-audio-extractor
.PHONY: lint-audio-extractor

lint-ruff-format-audio-extractor: ## format back-end Python sources with Ruff
	@echo 'lint:audio-extractor:ruff-format started…'
	@$(COMPOSE_RUN_AUDIO_EXTRACTOR_NO_DEPS) ruff format .
.PHONY: lint-ruff-format-audio-extractor

lint-ruff-check-audio-extractor: ## lint back-end Python sources with Ruff
	@echo 'lint:audio-extractor:ruff-check started…'
	@$(COMPOSE_RUN_AUDIO_EXTRACTOR_NO_DEPS) ruff check . --fix
.PHONY: lint-ruff-check-audio-extractor
lint-pylint-audio-extractor: ## lint back-end Python sources with pylint
	@echo 'lint:audio-extractor:pylint started…'
	@$(COMPOSE_RUN_AUDIO_EXTRACTOR_NO_DEPS) pylint audio_extractor
.PHONY: lint-pylint-audio-extractor


test: ## run project tests
	@$(MAKE) test-audio-extractor-parallel
	@$(MAKE) test-back-parallel
.PHONY: test

test-audio-extractor: ## run audio extractor tests
	@args="$(filter-out $@,$(MAKECMDGOALS))" && $(COMPOSE) run --rm audio-extractor-dev pytest $${args}
.PHONY: test-audio-extractor


test-audio-extractor-parallel: ## run audio extractor tests
	@args="$(filter-out $@,$(MAKECMDGOALS))" && $(COMPOSE) run --rm audio-extractor-dev pytest -n auto $${args}
.PHONY: test-audio-extractor-parallel

test-back: ## run back-end tests
	@args="$(filter-out $@,$(MAKECMDGOALS))" && \
	bin/pytest $${args:-${1}}
.PHONY: test-back

test-back-parallel: ## run all back-end tests in parallel
	@args="$(filter-out $@,$(MAKECMDGOALS))" && \
	bin/pytest -n auto $${args:-${1}}
.PHONY: test-back-parallel

makemigrations:  ## run django makemigrations for the Dictaphone project.
	@echo "$(BOLD)Running makemigrations$(RESET)"
	@$(COMPOSE) up -d postgresql
	@$(WAIT_DB)
	@$(MANAGE) makemigrations
.PHONY: makemigrations

migrate:  ## run django migrations for the Dictaphone project.
	@echo "$(BOLD)Running migrations$(RESET)"
	@$(COMPOSE) up -d postgresql
	@$(WAIT_DB)
	@$(MANAGE) migrate
.PHONY: migrate

superuser: ## Create an admin superuser with password "admin"
	@echo "$(BOLD)Creating a Django superuser$(RESET)"
	@$(MANAGE) createsuperuser --email admin@example.com --password admin
.PHONY: superuser

back-i18n-compile: ## compile the gettext files
	@$(MANAGE) compilemessages --ignore=".venv/**/*"
.PHONY: back-i18n-compile

back-i18n-generate: ## create the .pot files used for i18n
	@$(MANAGE) makemessages -a --keep-pot
.PHONY: back-i18n-generate

shell: ## connect to database shell
	@$(MANAGE) shell #_plus
.PHONY: dbshell

# -- Database

dbshell: ## connect to database shell
	docker compose exec app-dev python manage.py dbshell
.PHONY: dbshell

resetdb: FLUSH_ARGS ?=
resetdb: ## flush database and create a superuser "admin"
	@echo "$(BOLD)Flush database$(RESET)"
	@$(MANAGE) flush $(FLUSH_ARGS)
	@${MAKE} superuser
.PHONY: resetdb

env.d/development/common:
	cp -n env.d/development/common.dist env.d/development/common

env.d/development/postgresql:
	cp -n env.d/development/postgresql.dist env.d/development/postgresql

env.d/development/kc_postgresql:
	cp -n env.d/development/kc_postgresql.dist env.d/development/kc_postgresql
## start the wsgi (production) and development server## start the wsgi (production) and development server
# -- Internationalization

env.d/development/crowdin:
	cp -n env.d/development/crowdin.dist env.d/development/crowdin

env.d/development/audio-extractor \
env.d/development/rustfs \
env.d/development/keycloak:
	cp -n $@.dist $@

crowdin-download: ## Download translated message from Crowdin
	@$(COMPOSE_RUN_CROWDIN) download -c crowdin/config.yml
.PHONY: crowdin-download

crowdin-download-sources: ## Download sources from Crowdin
	@$(COMPOSE_RUN_CROWDIN) download sources -c crowdin/config.yml
.PHONY: crowdin-download-sources

crowdin-upload: ## Upload source translations to Crowdin
	@$(COMPOSE_RUN_CROWDIN) upload sources -c crowdin/config.yml
.PHONY: crowdin-upload

crowdin-upload-translations: ## Upload translations to Crowdin
	@$(COMPOSE_RUN_CROWDIN) upload translations -c crowdin/config.yml
.PHONY: crowdin-upload-translations

i18n-compile: ## compile all translations
i18n-compile: \
	back-i18n-compile
.PHONY: i18n-compile

i18n-generate: ## create the .pot files and extract frontend messages
i18n-generate: \
	back-i18n-generate \
	frontend-i18n-generate
.PHONY: i18n-generate

i18n-download-and-compile: ## download all translated messages and compile them to be used by all applications
i18n-download-and-compile: \
  crowdin-download \
  i18n-compile
.PHONY: i18n-download-and-compile

i18n-generate-and-upload: ## generate source translations for all applications and upload them to Crowdin
i18n-generate-and-upload: \
  i18n-generate \
  crowdin-upload
.PHONY: i18n-generate-and-upload


# -- Misc
clean: ## restore repository state as it was freshly cloned
	git clean -idx
.PHONY: clean

help:
	@echo "$(BOLD)Dictaphone Makefile"
	@echo "Please use 'make $(BOLD)target$(RESET)' where $(BOLD)target$(RESET) is one of:"
	@grep -E '^[a-zA-Z0-9_-]+:.*?## .*$$' $(firstword $(MAKEFILE_LIST)) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "$(GREEN)%-30s$(RESET) %s\n", $$1, $$2}'
.PHONY: help

frontend-i18n-extract: ## Check the frontend code and generate missing translations keys in translation files
	cd $(PATH_FRONT) && npm run i18n:extract
.PHONY: frontend-i18n-extract

frontend-i18n-generate: ## Generate the frontend json files used for Crowdin
frontend-i18n-generate: \
	crowdin-download-sources \
	frontend-i18n-extract
.PHONY: frontend-i18n-generate

# -- K8S
build-k8s-cluster: ## build the kubernetes cluster using kind
	./bin/start-kind.sh
.PHONY: build-k8s-cluster

start-tilt-keycloak: ## start the kubernetes cluster using kind, without Pro Connect for authentication, use keycloak
	DEV_ENV=dev-keycloak tilt up --namespace=dictaphone -f ./bin/Tiltfile
.PHONY: start-tilt-keycloak

stop-tilt-keycloak: ## Stop the kubernetes cluster using kind, without Pro Connect for authentication, use keycloak
	DEV_ENV=dev-keycloak tilt down --namespace=dictaphone -f ./bin/Tiltfile
.PHONY: stop-tilt-keycloak
