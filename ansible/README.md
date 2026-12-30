# ansible/ — AI-safe deploy API

Part of [isucon-loop-kit](../README.md). Contest servers are reached only through these playbooks (or `isuctl`), not ad-hoc `scp` loops.

## Commands

Preferred (from the kit root; these call the playbooks below):

```bash
isuctl provision
isuctl deploy --branch main
isuctl check
```

Raw form (`isuctl` runs this with cwd `ansible/`):

```bash
cd "$(git rev-parse --show-toplevel)/ansible"
ansible-playbook playbooks/init.yml
ansible-playbook playbooks/deploy.yml -e branch=main
ansible-playbook playbooks/check.yml
```

Day-0 inventory: `./scripts/day0-copy-inventory.sh` then edit IPs.

Contest knobs such as `unit_name` live in `inventory/group_vars/all.yml`, next to the inventory file. Ansible loads group vars from the inventory directory or the playbook directory, not from `ansible/group_vars` when playbooks sit in `playbooks/`.

AI contract: [AGENTS.md](./AGENTS.md) (also summarized in repo-root docs).
