.PHONY: stand stand-check projects projects-check

INVENTORY ?= ansible/inventory

# No `deps` target: the roles use ansible-builtin modules only. That is a
# constraint worth keeping — a stand is often a machine running whatever
# ansible its distribution ships, and every collection is one more thing to
# install before anything works.

# ARGS is for machines that keep a web terminal and a way in of their own
# (s8: pockterm comes from devops, the address from a tunnel): their dry-run
# is `make stand-check ARGS="--skip-tags terminal,expose"`, because the
# `terminal` role refuses a machine it did not install and `expose` asks for
# a name that such a machine never needed.
stand-check: ## Dry-run the stand playbook
	ansible-playbook -i $(INVENTORY) ansible/playbooks/stand.yml --check --diff $(ARGS)

stand: ## Configure the stand
	ansible-playbook -i $(INVENTORY) ansible/playbooks/stand.yml $(ARGS)

projects-check: ## Dry-run the projects playbook
	ansible-playbook -i $(INVENTORY) ansible/playbooks/projects.yml --check --diff $(ARGS)

projects: ## Check out the projects listed in projects.conf
	ansible-playbook -i $(INVENTORY) ansible/playbooks/projects.yml $(ARGS)
