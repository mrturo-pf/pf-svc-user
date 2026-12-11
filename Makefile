# ============================================================================
# pf-svc-user - PF user, workspace, membership, and identity-action service
# ============================================================================

# Service configuration (REQUIRED by common.mk)
APP_PORT := 8002
APP_MODULE := user_service.api:app

# Include shared targets from pf-svc-common/
include ../pf-svc-common/make/common.mk

# ============================================================================
# Service-specific variables
# ============================================================================

PF_SVC_USER_DATABASE_URL ?= postgresql+asyncpg://pf_db:pf_db@localhost:5432/pf_db

# ============================================================================
# Service-specific targets
# ============================================================================

.PHONY: env-write
env-write: ## Write .env file with service-specific defaults
	@printf 'PF_SVC_USER_DATABASE_URL=$(PF_SVC_USER_DATABASE_URL)\n' > $(ENV_FILE)
	@printf '\n# Tooling - corporate pip/npm registries (used by make install/check on VPN)\n' >> $(ENV_FILE)
	@printf 'CORPORATIVE_PIP_INDEX=$(CORPORATIVE_PIP_INDEX)\n' >> $(ENV_FILE)
	@printf 'CORPORATIVE_NPM_REGISTRY=$(CORPORATIVE_NPM_REGISTRY)\n' >> $(ENV_FILE)
	@printf 'CORPORATIVE_PROXY=$(CORPORATIVE_PROXY)\n' >> $(ENV_FILE)
	@echo "  $(ENV_FILE) written"
