"""Execute a notebook inside the command sandbox: python -I notebook.py NOTEBOOK OUTPUT.

Runs in the analysis environment (nbclient, nbformat, ipykernel) as the program of the run-notebook command,
whose descriptor sets "ipc_sockets": true. The kernel talks to this process over ZeroMQ's IPC transport:
unix-domain sockets below $TMPDIR (the run's temporary folder, the only place the sandbox lets a unix socket be
bound or reached). No TCP port is opened, and a cell cannot open one either.

The kernel is started as [this interpreter, -I, -W <IOPub warning filter>, -m, ipykernel_launcher, -f, <connection
file>]; the notebook's kernelspec name and kernelspec folders are ignored. -I keeps the workspace off the import
path while the kernel loads, so a workspace ipykernel_launcher.py or a module named like the standard library
(json.py) cannot replace the kernel or its dependencies. The kernel starts in the current folder (the workspace
root), so cells read data/... by relative path like the analysis scripts do. Under -I IPython does not add the
current folder to sys.path either, so cells cannot import workspace modules (like run-analysis scripts, which
also run with -I); they use the environment's packages. Every cell runs in
order; the first failing cell stops the run with exit code 1 and its error on stderr, and OUTPUT is not written.
An error output in any cell is a failure too, also in a cell tagged raises-exception (nbclient would continue).
On success the executed notebook is written to OUTPUT atomically (a temporary file in the same folder, then a
rename). The input notebook is never changed.

Known limit: ipykernel forwards output of child processes started from a cell (os.system, subprocess) through a
TCP pipe on 127.0.0.1, which the sandbox denies; that output is not captured. ipykernel's warning about it
("Couldn't bind IOPub Pipe to 127.0.0.1") is filtered with -W; every other warning and error stays on stderr.
"""
import atexit
import os
import re
import sys
import tempfile

# sockaddr_un.sun_path: 104 bytes on macOS, 103 characters plus the terminating NUL.
IPC_PATH_MAX = 103
PORT_SUFFIX = "-65535"
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# Python's -W matches the start of the warning message, literally and case-insensitively.
IOPUB_WARNING = "ignore:Couldn't bind IOPub Pipe to 127.0.0.1:UserWarning"


def kernel_argv():
    return [sys.executable, "-I", "-W", IOPUB_WARNING, "-m", "ipykernel_launcher", "-f", "{connection_file}"]


def cell_errors(notebook):
    """(cell index, ename, evalue) of every error output, whatever the cell's tags."""
    return [(index, output.get("ename", ""), output.get("evalue", ""))
            for index, cell in enumerate(notebook.cells) if cell.get("cell_type") == "code"
            for output in cell.get("outputs", []) if output.get("output_type") == "error"]


def fail(message, code=1):
    print(f"notebook: {message}", file=sys.stderr)
    return code


def write_atomically(notebook, output, nbformat):
    folder = os.path.dirname(os.path.abspath(output))
    os.makedirs(folder, exist_ok=True)
    handle, staged = tempfile.mkstemp(dir=folder, prefix="." + os.path.basename(output) + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            nbformat.write(notebook, stream)
        os.replace(staged, output)
    except BaseException:
        try:
            os.unlink(staged)
        except OSError:
            pass
        raise


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        return fail("usage: python -I notebook.py NOTEBOOK OUTPUT", 2)
    source, output = args
    temp = os.environ.get("TMPDIR", "")
    if not os.path.isabs(temp) or not os.path.isdir(temp):
        return fail("TMPDIR must name the run's temporary folder (an absolute, existing folder)", 2)
    prefix = os.path.join(temp, "k")
    if len(prefix + PORT_SUFFIX) > IPC_PATH_MAX:
        return fail(f"TMPDIR is too long for unix socket paths ({len(prefix + PORT_SUFFIX)} > {IPC_PATH_MAX} "
                    "characters)", 2)
    import nbformat
    from jupyter_client.kernelspec import KernelSpec, KernelSpecManager
    from jupyter_client.manager import KernelManager
    from nbclient import NotebookClient
    from nbclient.exceptions import CellExecutionError

    try:
        notebook = nbformat.read(source, as_version=4)
    except (OSError, ValueError) as error:
        return fail(f"cannot read {source}: {type(error).__name__}: {error}")
    class FixedSpecs(KernelSpecManager):
        """Every kernel name resolves to this interpreter's ipykernel, started isolated (-I)."""

        def get_kernel_spec(self, kernel_name):
            return KernelSpec(argv=kernel_argv(), display_name="Python 3 (FrameX analysis)", language="python")

    specs = FixedSpecs(kernel_dirs=[], ensure_native_kernel=False)
    manager = KernelManager(kernel_spec_manager=specs, kernel_name="python3", transport="ipc", ip=prefix)
    manager.connection_file = os.path.join(temp, "kernel.json")
    client = NotebookClient(notebook, km=manager, kernel_name="python3", startup_timeout=60,
                            resources={"metadata": {"path": os.getcwd()}})
    try:
        client.execute()
    except CellExecutionError as error:
        return fail(f"a cell failed; {output} was not written\n{ANSI.sub('', str(error))}")
    except Exception as error:  # kernel start or communication failure
        return fail(f"the notebook could not be executed ({type(error).__name__}: {error}); {output} was not written")
    finally:
        # nbclient registers a cleanup at exit that fails (AssertionError) once a failed start has cleared its
        # manager; this process shuts the kernel down itself.
        atexit.unregister(client._cleanup_kernel)
        if manager.has_kernel:
            try:
                manager.shutdown_kernel(now=True)
            except Exception:
                pass
    errors = cell_errors(notebook)
    if errors:
        index, name, value = errors[0]
        return fail(f"cell {index} recorded an error ({name}: {value}); {output} was not written")
    try:
        write_atomically(notebook, output, nbformat)
    except (OSError, ValueError) as error:
        return fail(f"cannot write {output}: {type(error).__name__}: {error}")
    print(f"executed {len(notebook.cells)} cells; wrote {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
