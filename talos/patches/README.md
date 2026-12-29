# Talos Patching

This directory contains Talos machine-configuration patches applied by `scripts/talos-genconfig.py` (invoked via `mise exec -- task talos:generate-config`).

<https://docs.siderolabs.com/talos/latest/configure-your-talos-cluster/system-configuration/patching>

## Patch Directories

Under this `patches` directory, there are several sub-directories that can contain patches referenced from `talos/talconfig.yaml` (or auto-discovered per node).
Each directory is optional and therefore might not be created by default.

- `global/`: patches that are applied to both the controller and worker configurations
- `controller/`: patches that are applied to the controller configurations
- `worker/`: patches that are applied to the worker configurations
- `${node-hostname}/`: patches that are auto-discovered and applied to the node with the specified hostname
