Azure CLI Enclave Extension
===========================

``az enclave`` manages local SNP enclave VMs using OpenVMM. The intended workflow
lets you generate launch artifacts with ``az enclave create`` or bring your own
compatible IGVM. Enclave is not yet a general-purpose image launcher.

Initial set up for development environment
------------------------------------------

Use Azure Linux 3.0 L1 with a compatible kernel exposing ``/dev/mshv``.
Have Python 3.12 with pip/venv, git, sudo, and a checkout containing Enclave ready.
No Azure login is required.

Run the developer bootstrap as your normal user, adjusting the paths if needed::

    export ENCLAVE_REPO="$HOME/azure-cli-extensions"
    export ENCLAVE_VENV="$HOME/.venvs/enclave-dev"
    bash "$ENCLAVE_REPO/src/enclave/scripts/bootstrap-dev.sh"
    source "$ENCLAVE_VENV/activate-enclave.sh"

``bootstrap-dev.sh`` creates a virtual environment, configures azdev with isolated
Azure CLI directories, and installs Enclave in editable mode with its Python
dependencies. Register the same editable extension in root's separate CLI
configuration once::

    sudo env AZURE_CONFIG_DIR=/root/.azure-enclave \
        AZURE_EXTENSION_DIR="$AZURE_EXTENSION_DIR" \
        "$ENCLAVE_VENV/bin/az" config set \
        extension.dev_sources="$ENCLAVE_REPO/src/enclave"

Always use the virtual environment's absolute ``az`` path under sudo, not
plain ``sudo az``. This runs your checkout and dependencies as root: use
trusted code in directories not writable by untrusted users.

Why separate setup? ``setup.py`` installs Python runtime dependencies with the extension.
``az enclave setup`` handles privileged host dependencies, not its own installation.
Keeping them separate avoids changing your Python environment as root.

Reactivating development environment
------------------------------------

In a new terminal or SSH session, restore the same paths and activate the
existing environment; no bootstrap or package installation is needed::

    export ENCLAVE_VENV="$HOME/.venvs/enclave-dev"
    source "$ENCLAVE_VENV/activate-enclave.sh"

Source edits take effect on the next CLI invocation. If dependencies or
packaging metadata change, stop managed instances before rerunning bootstrap.
Do not remove or update their environment/checkout while they are running.
Existing environments created without the bootstrap need one bootstrap run
to generate ``activate-enclave.sh``.

Testing extension using a wheel (.whl)
--------------------------------------

Install a trusted Enclave wheel to use or test a packaged version of the
extension. The target host does not need a development venv, azdev or a
source checkout. This tests the packaged artifact rather than editable
source; it does not change Enclave's prototype status or attestation limitations.

On the development machine, activate the development venv and build the extension::

    export ENCLAVE_REPO="$HOME/azure-cli-extensions"
    export ENCLAVE_VENV="$HOME/.venvs/enclave-dev"

    bash "$ENCLAVE_REPO/src/enclave/scripts/bootstrap-dev.sh"

    source "$ENCLAVE_VENV/activate-enclave.sh"

    azdev extension build enclave

The ``bootstrap-dev.sh`` installs azdev, setuptools and wheel, configures the repository,
and registers Enclave in the development environment. If that environment is
already set up and its dependencies have not changed, skip the bootstrap command
and source the activation script before building. Root extension registration
and ``az enclave setup`` are not required to build the wheel.

Copy the resulting ``.whl`` to the target host.

To test the wheel on the same machine as the development venv, first stop
any Enclave-managed instance and run ``deactivate`` to stop the venv. Make sure to
use the standard system-installed ``az`` when testing the wheel, not ``$ENCLAVE_VENV/bin/az``.

If Azure CLI is not installed outside the development venv, install it
system-wide on Azure Linux using tdnf::

    sudo tdnf install ca-certificates
    sudo tdnf install azure-cli
    hash -r

This installs the standard ``az`` command for normal-user and sudo use;
it does not modify the development venv. See the
`Azure CLI installation instructions for Azure Linux
<https://learn.microsoft.com/cli/azure/install-azure-cli-linux?view=azure-cli-latest&pivots=tdnf>`_
for details.

Verify that both invocations select the intended standard CLI installation::

    az --version
    sudo az --version

Install the wheel separately for your normal user and root, adjusting the
filename to match the artifact you copied::

    export ENCLAVE_WHEEL="$HOME/dist/enclave-0.1.0-py3-none-any.whl"

    az extension add --source "$ENCLAVE_WHEEL"
    sudo az extension add --source "$ENCLAVE_WHEEL"

    az enclave --help
    sudo az enclave --help

The normal-user installation supports image creation; root's installation
supports setup, launch and destroy. If Enclave is already installed, stop any
managed instances before replacing it and use ``--upgrade`` with the
extension installation commands.

Extension commands
------------------

The examples below assume the wheel is installed for your normal user and root
as described above, using the standard ``az`` outside the development environment.

Setup
~~~~~

Validate Azure Linux 3.0 and ``/dev/mshv``, install
``openvmm-0.2.0-2.azl3`` if absent, and verify its RPM version and integrity::

    sudo az enclave setup

.. list-table:: Setup parameters
   :header-rows: 1
   :widths: 25 12 63

   * - Parameter
     - Required
     - Description and default
   * - ``--yes``, ``-y``
     - No
     - Approve installation of the supported OpenVMM package without prompting. Disabled by default.

Create
~~~~~~

Build an IGVM using the dependency archive, enclave application, and init
script packaged with the extension. Run as your normal user on Linux L1
with GNU cpio and gzip installed::

    az enclave create \
        --output-file "$HOME/images/enclave.igvm"

.. list-table:: Create parameters
   :header-rows: 1
   :widths: 25 12 63

   * - Parameter
     - Required
     - Description and default
   * - ``--output-file``
     - Yes
     - Destination IGVM filename. Existing files are rejected unless ``--force`` is used.
   * - ``--dependency-bundle``
     - No
     - Trusted tar/tar.gz archive or bundle directory. Defaults to the packaged dependency archive.
   * - ``--application``
     - No
     - Prebuilt static x86-64 ELF binary installed as ``/bin/enclave_app``. Defaults to the packaged application.
   * - ``--init-script``
     - No
     - Complete guest startup script with a shebang and LF line endings. Defaults to the packaged init.
   * - ``--workspace``
     - No
     - Parent directory for private build files, with enough space and execution support.
       Defaults to the system temporary directory, honoring ``TMPDIR``.
   * - ``--signing-key``
     - No
     - Unencrypted PEM ECDSA P-384 private key for SNP ID-block signing. Requires OpenSSL; no signing by default.
   * - ``--keep-intermediates``
     - No
     - Retain the private build directory and stage logs after success. Disabled by default.
   * - ``--force``
     - No
     - Replace an existing output image after a successful build, with confirmation. Disabled by default.
   * - ``--yes``, ``-y``
     - No
     - Skip the ``--force`` replacement confirmation. Disabled by default.
   * - ``--verbose``
     - No
     - Show build-stage progress without enabling guest debugging. Disabled by default.
   * - ``--debug``
     - No
     - Enable diagnostic logging and SNP guest debugging. Disabled by default; do not use for production images.

Failed or interrupted builds automatically retain their private build directory
and stage logs and report the path for debugging. Successful builds normally
delete temporary files and stage logs.
Cleanup failures report any remaining paths so they can be inspected and removed;
if cleanup fails after publication, the completed output image remains.

The packaged inputs are under ``azext_enclave/dependencies/``:

* ``dependencies.tar.gz``: the trusted ``measured-pcie-v1`` bundle containing
  the kernel, base initrd, SNP boot shim, ``igvmfilegen``, guest manifest,
  and artifact hashes.
* ``enclave_app``: the static x86-64 application installed as
  ``/bin/enclave_app``.
* ``initramfs/enclave-init``: the default guest startup script, which starts
  the application on guest vsock port 4050.

Guest debugging is disabled by default, regardless of the bundle's setting.
``--debug`` also shows intermediate paths.

Launch
~~~~~~

Create and resume a VM from the IGVM supplied with ``--igvm``, then wait for
a guest response containing an SNP-shaped report. This can be create's
output or your own compatible IGVM. Run as root on L1,
using an optional name prefix. Set ``IGVM`` to your image::

    export IGVM="$HOME/images/enclave.igvm"
    sudo az enclave launch --name-prefix demo --igvm "$IGVM"

.. list-table:: Launch parameters
   :header-rows: 1
   :widths: 25 12 63

   * - Parameter
     - Required
     - Description and default
   * - ``--igvm``
     - Yes
     - Path to an existing compatible SNP enclave image.
   * - ``--name-prefix``
     - No
     - Prefix of 1-24 ASCII letters, digits, underscores or hyphens, starting with a letter or digit.
       Defaults to ``enclave``; launch appends a fresh GUID.
   * - ``--openvmm``
     - No
     - OpenVMM executable path or command name. Defaults to ``openvmm`` on ``PATH``.
   * - ``--timeout``
     - No
     - Startup and guest-readiness timeout in seconds. Defaults to 120.
   * - ``--force``
     - No
     - Destroy the managed instance blocking launch, archive its logs, and retry once, with confirmation.
       Disabled by default.
   * - ``--yes``, ``-y``
     - No
     - Skip the ``--force`` replacement confirmation. Disabled by default.
   * - ``--allow-untested-runtime``
     - No
     - Skip the supported runtime package check. Disabled by default; for testing only.
       You must ensure runtime compatibility.

Launch returns the immutable full name, for example
``demo-01234567-89ab-4cde-8fab-0123456789ab``. All subsequent commands require
the exact full name, never a prefix.

Currently, only one Enclave-managed enclave may be active on an L1, even with
different names. Without replacement, the existing runtime must stop before
another launch can succeed.

Destroy
~~~~~~~

Stop the VM and OpenVMM, wait for log writers to exit, archive logs, and remove
instance data. Run on the same L1 host::

    sudo az enclave destroy --name "$ENCLAVE_NAME"

.. list-table:: Destroy parameters
   :header-rows: 1
   :widths: 25 12 63

   * - Parameter
     - Required
     - Description and default
   * - ``--name``, ``-n``
     - Yes
     - Exact full ``<prefix>-<guid>`` name returned by launch. Prefixes are not resolved.
   * - ``--timeout``
     - No
     - Shutdown RPC timeout in seconds. Defaults to 30; cleanup has additional bounded grace periods.
   * - ``--discard-logs``
     - No
     - Discard this instance's unarchived logs instead of archiving them. Disabled by default.
       Existing archives are unchanged.

By default only ``com1.log``, ``openvmm.log`` and ``supervisor.log`` are copied
to ``/var/log/enclave/<full-name>/``.

Failed destruction is not confirmation that the VM stopped; inspect the
reported status, error and paths.

After the instance's OpenVMM and supervisor exit, a new instance can be launched
with a fresh generated name. The host-wide guard remains held while either
process lives.

Always destroy test instances before leaving the shell: leaving the shell does
not stop them, and a host reboot does not automatically restart them.

Processes and connections
~~~~~~~~~~~~~~~~~~~~~~~~~

The launching CLI starts a detached Python supervisor, which starts OpenVMM
as its child. Both outlive the CLI command::

    az enclave launch / destroy -- gRPC via rpc.sock --> OpenVMM
    az enclave launch ---------- CONNECT via vsock.sock --> guest app, port 4050
    supervisor <------------ COM1 via serial.sock ---- OpenVMM
        |
        +-- owns and reaps the OpenVMM child

These are three separate local Unix-socket connections:

* ``rpc.sock`` carries management RPCs, not application requests. Closing
  the CLI's gRPC channel does not stop OpenVMM.
* ``vsock.sock`` is OpenVMM's guest relay. Launch sends ``CONNECT 4050``,
  waits for ``OK``, then exchanges a newline-delimited JSON request and
  response with the enclave application.
* ``serial.sock`` is the supervisor's listener for OpenVMM's COM1 connection.
  The supervisor writes guest serial output to ``com1.log`` and directs
  OpenVMM stdout/stderr to ``openvmm.log``. Its own output goes to
  ``supervisor.log``.

A host-wide lock permits only one Enclave-managed runtime. Its descriptor is
inherited by the supervisor and OpenVMM, so the lock remains held while
either process survives the CLI. A separate per-instance lock prevents
concurrent commands from managing the same instance.

User and root CLI configuration
-------------------------------

Enclave currently requires root for setup, launch, and destroy: setup
can install system packages, while launch/destroy manage the host's VM
runtime, access ``/dev/mshv``, and use root-owned instance state. Developer
bootstrap, image creation, and ordinary help commands do not need sudo.
Outside the development environment, normal-user and sudo commands use their
respective Azure CLI configurations and wheel installations. Install or upgrade
the same wheel for both users as described above. Run image creation without
sudo; no development environment variables are required.

View launch evidence
--------------------

After successful guest readiness, launch saves the JSON response under the
instance directory. Enclave requires root-owned state directories with mode
``0700`` under the fixed root. Your normal user cannot
enter these directories; use sudo to read the evidence directly without
changing directories::

    sudo python3 -m json.tool \
        "/var/lib/enclave/instances/$ENCLAVE_NAME/response.json"

``evidence.report`` is the hex-encoded 1184-byte SNP report. Enclave checks the
report's shape, **not** its signature, measurement, challenge binding, or
certificate chain. Successful launch is not verified attestation and
performs no key release.
