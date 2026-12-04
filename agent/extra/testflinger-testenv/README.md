# testflinger-testenv container
[![amd64][docker-amd64-badge]][ghcr-package]
[![arm64][docker-arm64-badge]][ghcr-package]
[![s390x][docker-s390x-badge]][ghcr-package]

This Dockerfile creates a basic test environment for running the test phase of testflinger agents in a Docker container.

It ships the agent-side parts of canonical/certification-lab-ci-tools
(the `scriptlets` on PATH and the `launcher`, `toolbox` and `snapstore`
packages).

## Local build

From this directory:

```shell
docker build --build-arg BASE_IMAGE=ubuntu:22.04 -t testflinger-testenv .
```

The certification-lab-ci-tools version is pinned by the `TOOLS_REF` build
argument (a branch or tag, installed via the repo's `install_tools.sh`).
To try a different branch or tag locally:

```shell
docker build --build-arg TOOLS_REF=<branch or tag> .
```

## Usage

The testflinger agent host charm runs this image for the test
phase by default (see [`tf-test`][tf-test] in the charm), so the tools are
available to test commands without any extra setup.

The `scriptlets` and the `toolbox`, `launcher` and `snapstore` commands are
available on PATH for the `ubuntu` user:

```shell
docker run --rm -it ghcr.io/canonical/testflinger/testflinger-testenv:jammy
```

The tools live in `/home/ubuntu/tools`, which is also the default `tools`
path relative to the home directory. To override them with another branch
or tag, run the bundled installer from the home directory (add
`--skip-device` if the scriptlets should not be copied to the device):

```shell
cd /home/ubuntu
source install_tools.sh tools --branch <branch or tag> --skip-device
```

Using a different path leaves the bundled scriptlets earlier in `PATH`.

If the device user is not `ubuntu`, export `DEVICE_USER` before using the
scriptlets that connect to the device.

[docker-amd64-badge]: https://img.shields.io/badge/arch-amd64-blue?logo=docker&logoColor=white
[docker-arm64-badge]: https://img.shields.io/badge/arch-arm64-blue?logo=docker&logoColor=white
[docker-s390x-badge]: https://img.shields.io/badge/arch-s390x-blue?logo=docker&logoColor=white
[ghcr-package]: https://github.com/canonical/testflinger/pkgs/container/testflinger%2Ftestflinger-testenv
[tf-test]: ../../charms/testflinger-agent-host-charm/src/tf-cmd-scripts/tf-test